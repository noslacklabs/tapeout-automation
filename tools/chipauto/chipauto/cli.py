"""Development CLI. Missing implementation stages always produce a nonzero result."""
from __future__ import annotations

import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import shutil
import sys

from . import PROFILE_VERSION, SCHEMA_VERSION, __version__
from .config import ConfigError, load_project
from .config.project import ProjectConfig
from .probe import run_probe
from .runner.execution import atomic_write_json, create_run, execute_stages, sha256_file
from .runner.results import (
    Artifact, BuildResult, CheckResult, CheckStatus, StageResult, StageStatus,
    CHIP_TIMING_IDS,
    MINIMUM_REQUIRED_CHECKS, MINIMUM_REQUIRED_ARTIFACTS,
)
from .targets.scl_c1d.stages.assembly import assembly_stage
from .stages.design_model import load_design
from .targets.scl_c1d.stages.drc import drc_stage
from .stages.elaboration import elaboration_stage
from .targets.scl_c1d.stages.lvs import lvs_stage
from .targets.scl_c1d.stages.pnr import pnr_stage
from .targets.scl_c1d.stages.presubmit import presubmit_stage
from .targets.scl_c1d.stages.chip_timing import chip_sta_stage, with_parasitic_artifacts
from .targets.scl_c1d.stages.signoff import extraction_stage, sta_stage
from .targets.scl_c1d.stages.simulation import STAND_IN_LIMITATION, routed_tests_stage, rtl_tests_stage
from .targets.scl_c1d.stages.synthesis import synthesis_stage
from .targets.scl_c1d.stages.technology import technology_stage
from .signoff.project_checks import evaluate_groups, project_check_rows, project_check_stages
from .targets.scl_c1d.profile import load_profile, profile_path
from .targets.librelane.pdks import PROCESSES
from .toolchain import Toolchain, ToolchainError, doctor, load_toolchain
from .validation import validate_project_configuration


@contextmanager
def active_run(root, protected, kind):
    with create_run(root, protected) as run:
        atomic_write_json(run.path / 'result.json', dict(kind=kind, exit_code=2, complete=False,
            error='Run has not completed', chip_build='NOT RUN', signoff_ready=False))
        try:
            yield run
        except BaseException as error:
            atomic_write_json(run.path / 'result.json', dict(kind=kind,
                exit_code=130 if isinstance(error, KeyboardInterrupt) else 2, complete=False,
                error=f'{type(error).__name__}: {error}', signoff_ready=False))
            raise


def snapshot_project(project: ProjectConfig, run_dir: Path) -> Artifact:
    rows = []
    for source in project.dependencies:
        relative = source.relative_to(project.directory)
        target = run_dir / 'inputs/project' / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        expected = sha256_file(source)
        shutil.copyfile(source, target)
        if sha256_file(target) != expected or sha256_file(source) != expected:
            raise ConfigError(f'input changed while snapshotting: {source}')
        rows.append(dict(original=str(source), snapshot=str(target.relative_to(run_dir)), sha256=expected))
    manifest = run_dir / 'input-manifest.json'
    atomic_write_json(manifest, rows)
    atomic_write_json(run_dir / 'resolved-project.json', project.to_dict())
    return Artifact('input-manifest.json', sha256_file(manifest))


def _stage_to_dict(stage: StageResult) -> dict[str, Any]:
    from dataclasses import asdict
    from enum import Enum
    def convert(value: Any) -> Any:
        if isinstance(value, Enum):
            return value.value
        if isinstance(value, dict):
            return {k: convert(v) for k, v in value.items()}
        if isinstance(value, (list, tuple)):
            return [convert(v) for v in value]
        return value
    return convert(asdict(stage))


def write_run_manifest(
    run_dir: Path,
    project: ProjectConfig,
    toolchain: Toolchain,
    start_time: str,
    end_time: str,
    argv: list[str],
) -> Artifact:
    profile_hash = sha256_file(profile_path())
    manifest_path = run_dir / "input-manifest.json"
    manifest_hash = sha256_file(manifest_path)
    toolchain_hash = sha256_file(toolchain.path)

    allowlisted_env = {
        k: os.environ[k]
        for k in ("LANG", "LC_ALL", "PATH", "PYTHONUTF8", "PYTHONIOENCODING", "TMPDIR")
        if k in os.environ
    }

    manifest_data = {
        "chipauto_version": __version__,
        "schema_version": SCHEMA_VERSION,
        "profile_version": PROFILE_VERSION,
        "profile_sha256": profile_hash,
        "argv": list(argv),
        "start_time": start_time,
        "end_time": end_time,
        "platform": sys.platform,
        "python_version": sys.version,
        "toolchain_sha256": toolchain_hash,
        "input_manifest_sha256": manifest_hash,
        "seed": project.resources.seed,
        "threads": project.resources.threads,
        "timeout_seconds": project.resources.timeout_seconds,
        "environment_overrides": {},
        "environment_snapshot": allowlisted_env,
    }
    out_file = run_dir / "run-manifest.json"
    atomic_write_json(out_file, manifest_data)
    return Artifact("run-manifest.json", sha256_file(out_file))


def _validation_stages(project: ProjectConfig, toolchain: Toolchain, run_path: Path, label: str):
    """Run the toolchain, elaboration and configuration gates for one run.

    Returns (toolchain_stage, elaboration_stage, configuration_stage, rows), or
    None after recording a cancelled result.
    """
    profile_path()  # a missing private profile stops the run before any tool starts
    environment = doctor(toolchain, run_path / 'doctor')
    if environment['exit_code'] == 130:
        result = BuildResult((StageResult('toolchain', StageStatus.CANCELLED),), cancelled=True)
        atomic_write_json(run_path / 'result.json', result.to_dict())
        print(f'{label} cancelled: {run_path}')
        return None
    doc_evidence = Artifact('doctor/doctor.json', sha256_file(run_path / 'doctor/doctor.json'))
    toolchain_status = CheckStatus.PASS if environment['exit_code'] == 0 else CheckStatus.FAIL
    toolchain_check = CheckResult('toolchain', toolchain_status, evidence=(doc_evidence,), input_hashes={'toolchain': sha256_file(toolchain.path)})
    toolchain_stage = StageResult('toolchain', StageStatus.SUCCEEDED if toolchain_status == CheckStatus.PASS else StageStatus.FAILED,
                                  checks=(toolchain_check,), artifacts=(doc_evidence,),
                                  failure_kind=None if toolchain_status == CheckStatus.PASS else 'infrastructure')

    if toolchain_status != CheckStatus.PASS:
        elab_stage = StageResult('elaboration', StageStatus.BLOCKED, failed_ancestors=('toolchain',),
                                 checks=(CheckResult('elaboration', CheckStatus.NOT_RUN),))
    else:
        try:
            elab_spec = elaboration_stage(project, toolchain, run_path)
        except ConfigError as err:
            # Rejected before Yosys runs (parameters, defines, include names). Record
            # the reason as evidence so the FAIL row is attributable.
            rejected = run_path / 'elaboration-rejected.json'
            atomic_write_json(rejected, dict(schema_version=1, stage='elaboration', failure_kind='configuration', message=str(err)))
            evidence = Artifact(rejected.name, sha256_file(rejected))
            elab_check = CheckResult('elaboration', CheckStatus.FAIL, message=str(err), evidence=(evidence,),
                                     input_hashes={'configuration': sha256_file(run_path / 'resolved-project.json')})
            elab_stage = StageResult('elaboration', StageStatus.FAILED, checks=(elab_check,), artifacts=(evidence,),
                                     failure_kind='configuration', error=str(err))
        else:
            elab_summary = execute_stages(run_path, (elab_spec,))
            if elab_summary.cancelled:
                result = BuildResult((StageResult('elaboration', StageStatus.CANCELLED),), cancelled=True)
                atomic_write_json(run_path / 'result.json', result.to_dict())
                print(f'{label} cancelled: {run_path}')
                return None
            elab_stage = elab_summary.stages[0]

    elab_json = run_path / 'stages/elaboration/elab.json'
    design = None
    if elab_json.is_file():
        try:
            design = load_design(json.loads(elab_json.read_text(encoding='utf-8')), project.top)
        except Exception:
            design = None

    config_check, val_rows = validate_project_configuration(project, run_path, design, load_profile())
    inherited_failed = tuple(s.id for s in (toolchain_stage, elab_stage) if s.status == StageStatus.FAILED)
    if inherited_failed:
        config_stage = StageResult('configuration', StageStatus.BLOCKED, failed_ancestors=inherited_failed,
                                   checks=(CheckResult('configuration', CheckStatus.NOT_RUN),), artifacts=config_check.evidence)
    elif config_check.status == CheckStatus.FAIL:
        config_stage = StageResult('configuration', StageStatus.FAILED, failure_kind='configuration',
                                   checks=(config_check,), artifacts=config_check.evidence)
    elif config_check.status != CheckStatus.PASS:
        config_stage = StageResult('configuration', StageStatus.FAILED, failure_kind='infrastructure',
                                   error=f'configuration gate incomplete: {config_check.message}',
                                   checks=(config_check,), artifacts=config_check.evidence)
    else:
        config_stage = StageResult('configuration', StageStatus.SUCCEEDED, checks=(config_check,), artifacts=config_check.evidence)
    return toolchain_stage, elab_stage, config_stage, val_rows


def _print_summary(stages, val_rows) -> None:
    """Report what each stage actually recorded, so a blocked stage never reads as PASS."""
    for stage in stages:
        for check in stage.checks:
            print(f'  {check.id}: {check.status.value}')
            if check.status == CheckStatus.FAIL and check.message:
                print(f'    {check.message}')
    config_stage = stages[-1]
    if config_stage.status != StageStatus.BLOCKED:
        first_fail = next((r for r in val_rows if r.status == CheckStatus.FAIL), None)
        first_open = next((r for r in val_rows if r.status == CheckStatus.NOT_RUN), None)
        if first_fail:
            print(f'  First failing row: {first_fail.id}: {first_fail.message}')
        elif first_open:
            print(f'  First open row: {first_open.id}: {first_open.message}')


# Required checks each physical stage owns.  When a stage is blocked, or
# fails before it can judge anything, its checks are recorded on that stage as
# NOT RUN, so the result names the cause.  The project-check stages depend on
# the project; `_owned_checks` adds theirs.
STAGE_CHECKS = {
    "synthesis": ("mapped_netlist",), "pnr": ("routing", "routing_overlap"),
    "assembly": ("assembly", "power_connectivity"),
    "drc": ("drc",), "drc_flat": ("drc_flat",), "lvs": ("lvs",), "presubmit": ("presubmit",),
    "extraction": ("parasitic_artifact", "parasitic_units", "parasitic_coverage"),
    "chip_sta": CHIP_TIMING_IDS,
    "sta": ("timing_coverage", "timing_setup", "timing_hold", "timing_limits",
            "parasitic_validation", "sdf_min", "sdf_typ", "sdf_max"),
    "rtl_tests": ("rtl_tests",), "routed_tests": ("routed_tests", "sdf_annotation_probe"),
}


def _owned_checks(project: ProjectConfig) -> dict[str, tuple[str, ...]]:
    derived = tuple(d.check for d in project.clock.derived_outputs)
    return {**STAGE_CHECKS, "synthesis": ("mapped_netlist", *derived), **project_check_rows(project)}


def _with_owned_checks(stage: StageResult, owners: dict[str, tuple[str, ...]] = STAGE_CHECKS) -> StageResult:
    """Attach missing owned checks as NOT RUN rows without replacing or duplicating reported rows."""
    owned = owners.get(stage.id, ())
    blocked = stage.status == StageStatus.BLOCKED
    unjudged = stage.status == StageStatus.FAILED and stage.failure_kind == "infrastructure"
    if not owned or not (blocked or unjudged):
        return stage
    present = {check.id for check in stage.checks}
    missing = [check for check in owned if check not in present]
    if not missing:
        return stage
    reason = "blocked by " + ", ".join(stage.failed_ancestors) if blocked else stage.error or "stage failed"
    return StageResult(stage.id, stage.status, error=stage.error, failure_kind=stage.failure_kind,
                       artifacts=stage.artifacts, failed_ancestors=stage.failed_ancestors,
                       checks=(*stage.checks, *(CheckResult(check, CheckStatus.NOT_RUN, message=reason) for check in missing)))


def _reverify_recorded_artifacts(run_path: Path, stages) -> tuple[StageResult | None, set[str], dict[str, str]]:
    """Re-hash every recorded artifact of succeeded or design-failed stages, once per path.

    Also verifies snapshot files listed in ``input-manifest.json`` so a later
    stage (in particular an unsandboxed project check script) cannot alter
    snapshotted inputs undetected.  Returns the integrity stage (or None), the
    ids of stages with a mismatch, and the hash computed for each distinct
    recorded path.
    """
    from pathlib import PureWindowsPath
    run_root = run_path.resolve()
    current: dict[str, str] = {}
    mismatches: list[str] = []
    tampered: set[str] = set()
    for stage in stages:
        judged = stage.status == StageStatus.SUCCEEDED or (
            stage.status == StageStatus.FAILED and stage.failure_kind == "design")
        if not judged:
            continue
        for recorded in stage.artifacts:
            if recorded.path not in current:
                target = run_path / recorded.path
                current[recorded.path] = sha256_file(target) if target.is_file() else ""
            if current[recorded.path] != recorded.sha256:
                tampered.add(stage.id)
                mismatches.append(recorded.path)
                continue
            if recorded.path.replace("\\", "/") == "input-manifest.json":
                try:
                    rows = json.loads((run_path / recorded.path).read_text(encoding="utf-8"))
                    if not isinstance(rows, list):
                        raise ValueError("input-manifest.json is not a list")
                except (OSError, ValueError):
                    tampered.add(stage.id)
                    mismatches.append(recorded.path)
                    continue
                for row in rows:
                    rel = row.get("snapshot") if isinstance(row, dict) else None
                    expected = row.get("sha256") if isinstance(row, dict) else None
                    if not isinstance(rel, str) or not isinstance(expected, str):
                        tampered.add(stage.id)
                        mismatches.append(recorded.path)
                        continue
                    rel_path = Path(rel)
                    rel_win = PureWindowsPath(rel)
                    snap_target = (run_root / rel_path).resolve()
                    if rel_path.is_absolute() or rel_win.drive or ".." in rel_path.parts or not snap_target.is_relative_to(run_root):
                        tampered.add(stage.id)
                        mismatches.append(rel)
                        continue
                    norm = rel.replace("\\", "/")
                    if norm not in current:
                        current[norm] = sha256_file(snap_target) if snap_target.is_file() else ""
                    if current[norm] != expected:
                        tampered.add(stage.id)
                        mismatches.append(norm)
    if not mismatches:
        return None, tampered, current
    message = "recorded artifact changed after its stage completed: " + ", ".join(dict.fromkeys(mismatches))
    stage = StageResult(
        "artifact_integrity", StageStatus.FAILED, failure_kind="infrastructure", error=message,
        checks=(CheckResult("artifact_integrity", CheckStatus.NOT_RUN, message=message),))
    return stage, tampered, current


def _librelane_command(args, argv: list[str]) -> int | None:
    """Route projects and toolchains of the LibreLane target; None means the SCL path."""
    from .targets import LIBRELANE, TargetError, project_target, toolchain_target
    try:
        if args.command == 'doctor':
            if toolchain_target(args.toolchain) != LIBRELANE:
                return None
            from .targets.librelane.build import doctor as librelane_doctor
            return librelane_doctor(args.toolchain, args.pdk)
        if project_target(args.project) != LIBRELANE:
            return None
        from .targets.librelane import build as ll
        from .targets.librelane.project import load_project as load_ll_project
        if args.command == 'validate':
            if args.structure_only or not args.toolchain:
                project = load_ll_project(args.project)
                code = 0 if args.structure_only else 2
                report = dict(schema_version=1, kind='structural-validation', target=LIBRELANE, structure='PASS',
                              project=project.to_dict(), full_validation='NOT RUN', exit_code=code, signoff_ready=False)
                if args.json:
                    atomic_write_json(args.json, report)
                print(json.dumps(report, indent=2, ensure_ascii=True))
                if code:
                    print(f"chipauto: {project.path}: full validation needs --toolchain", file=sys.stderr)
                return code
            return ll.build(args.project, args.toolchain, argv, preflight_only=True)
        return ll.build(args.project, args.toolchain, argv, preflight_only=args.preflight_only)
    except TargetError as error:
        print(f'chipauto: {error}', file=sys.stderr)
        return 2
    except ValueError as error:  # ProjectError / ToolchainError of the LibreLane target
        if type(error).__module__.startswith('chipauto.targets.librelane'):
            print(f'chipauto: {error}', file=sys.stderr)
            return 2
        raise


def _default_pdk() -> str:
    """The open PDK of this installation: CHIPAUTO_PDK, which the container image and env.sh set."""
    name = os.environ.get('CHIPAUTO_PDK') or 'ihp-sg13g2'
    if name not in PROCESSES:
        raise SystemExit(f"CHIPAUTO_PDK is {name!r}; use {', '.join(PROCESSES)}")
    return name


def _default_toolchain() -> Path | None:
    """The container image sets CHIPAUTO_TOOLCHAIN; an explicit --toolchain always wins."""
    value = os.environ.get('CHIPAUTO_TOOLCHAIN')
    return Path(value) if value else None


def _install_command(args) -> int:
    from .install import PDKS, InstallError, init_toolchain, install_pdk, register_pdk
    try:
        if args.command == 'pdk' and args.pdk_command == 'list':
            for source in PDKS.values():
                state = 'qualified' if PROCESSES[source.name].qualified else 'not qualified'
                print(f'{source.name}\t{state}\t{source.commit}\t{source.url}\t(pinned by {source.pinned_by})')
            return 0
        if args.command == 'pdk':
            root = install_pdk(args.name, args.prefix)
            print(root)
            if args.toolchain is not None and args.toolchain.is_file():
                if register_pdk(args.toolchain, args.name, root):
                    print(f'Added {args.name} to {args.toolchain}')
            return 0
        init_toolchain(args.out, args.librelane, args.pdk_root, args.tools, args.lib, args.pythonpath,
                       args.pdk, args.force)
        print(f'Wrote {args.out}; check it with: chipauto doctor --toolchain {args.out}')
        return 0
    except InstallError as error:
        print(f'chipauto: {error}', file=sys.stderr)
        return 2


def _toolchain_yosys() -> str | None:
    value = os.environ.get('CHIPAUTO_TOOLCHAIN')
    if not value:
        return None
    try:
        from .targets.librelane.toolchain import load_toolchain as load_ll
        return shutil.which('yosys', path=os.pathsep.join(load_ll(value).search_path))
    except (ValueError, OSError):
        return None


def _init_command(args) -> int:
    from .scaffold import ScaffoldError, init_project
    yosys = args.yosys or shutil.which('yosys') or (_toolchain_yosys() if args.rtl else None)
    try:
        written = init_project(args.directory, args.target, args.name, args.top, args.rtl, args.clock, args.reset,
                               args.reset_active, args.period_ns, args.pdk, yosys, args.force)
    except ScaffoldError as error:
        print(f'chipauto: {error}', file=sys.stderr)
        return 2
    chip = Path(args.directory) / 'chip.toml'
    if args.json:
        print(json.dumps({'project': str(Path(args.directory).absolute()), 'written': [str(p) for p in written],
                          'next': f'chipauto build {chip}'}, indent=2))
        return 0
    for path in written:
        print(f'wrote {path}')
    print(f'Next: review the placeholders in {chip}, then run chipauto build {chip}')
    return 0


def _report_command(args) -> int:
    from .report import RENDERERS, ReportError, build_report, write_report
    try:
        report = build_report(args.path, verify=args.verify)
        if args.out:
            write_report(report, args.out, args.format)
            print(f'{report.verdict}: report written to {args.out}')
        else:
            sys.stdout.write(RENDERERS[args.format](report))
    except ReportError as error:
        print(f'chipauto: {error}', file=sys.stderr)
        return 2
    if args.verify and (report.changed or report.integrity_problems):
        return 2
    return report.exit_code if args.exit_code else 0


def _agent_command(args) -> int:
    from .agent.loop import AgentError, run_agent
    from .agent.workspace import WorkspaceError
    project = args.project.parent if args.project.name == 'chip.toml' else args.project
    echo = (lambda *a: print(*a, file=sys.stderr)) if args.json else print
    try:
        model = None
        if args.model_url:
            from .agent.model import ModelPolicy
            if not args.model:
                raise ValueError('--model-url needs --model')
            model = ModelPolicy(args.model_url, args.model, args.model_timeout)
        result = run_agent(project, args.out, args.max_attempts, args.allow_floorplan, args.toolchain, args.log,
                           echo=echo, model=model)
    except (AgentError, WorkspaceError, ValueError) as error:
        print(f'chipauto: {error}', file=sys.stderr)
        return 2
    code = 0 if result['outcome'] == 'done' else 1 if result['best_exit_code'] == 1 else 2
    if args.json:
        print(json.dumps({**result, 'exit_code': code}, indent=2))
        return code
    print(f"\n{result['outcome']}: {result['reason']}")
    print(f"best attempt: {result['best_attempt']} (exit {result['best_exit_code']}); log: {result['log']}")
    if result['diff'] and result['outcome'] == 'done':
        print('changes against the original project:\n' + result['diff'])
    return code


def _spec_command(args) -> int:
    from . import guide
    try:
        if args.spec_command == 'questions':
            value = guide.questions(args.target)
        elif args.spec_command == 'check':
            value = guide.check_spec(args.spec)
        else:
            if args.replace and args.directory.exists() and not guide.is_draft(args.directory):
                raise guide.SpecError('--replace works only on a draft project')
            value = guide.create_project(args.spec, args.directory, force=args.replace, pdk=args.pdk)
    except (guide.SpecError, OSError) as error:
        print(f'chipauto: {error}', file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(value, indent=2))
    elif args.spec_command == 'questions':
        print('Ask the person, in order:')
        for q in value['questions']:
            print(f"- {q['ask']}" + (f" (default: {q['default']})" if q.get('default') else ''))
        print('\nTarget limits:')
        for target, limit in value['limits'].items():
            print(f"- {target}: pins {limit['pins']}; clock period {limit['clock_period_ns'][0]:g} to {limit['clock_period_ns'][1]:g} ns")
        print('\nExample spec.toml:\n' + value['example'])
    elif args.spec_command == 'check':
        for line in value['problems']:
            print(f'problem: {line}')
        for line in value['warnings']:
            print(f'warning: {line}')
        print('spec OK' if value['ok'] else 'fix the problems above')
    else:
        for rel in value['written']:
            print(f"wrote {Path(value['project']) / rel}")
        print('Next: ' + '; '.join(value['next']))
    return 0 if args.spec_command != 'check' or value['ok'] else 1


def _build_json(args, argv: list[str]) -> int:
    """Run the build with its progress on stderr, then print a JSON summary of the new run on stdout."""
    from .agent.loop import newest_run
    from .agent.summary import summarize
    project = args.project.parent if args.project.name == 'chip.toml' else args.project
    before = {p.name for p in (project / 'builds').glob('run-*')} if (project / 'builds').is_dir() else set()
    sys.stdout.flush()
    saved = os.dup(1)
    os.dup2(2, 1)
    try:
        code = main([a for a in argv if a != '--json'])
    finally:
        sys.stdout.flush()
        os.dup2(saved, 1)
        os.close(saved)
    run = newest_run(project)
    if run is None or run.name in before:
        print(json.dumps({'exit_code': code, 'run': None, 'verdict': 'NOT RUN'}, indent=2))
    else:
        print(json.dumps({**summarize(run), 'exit_code': code}, indent=2, default=str))
    return code


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog='chipauto', description='Digital chip projects from RTL to a checked layout, on open processes.')
    parser.add_argument('--version', action='version', version=__version__)
    commands = parser.add_subparsers(dest='command', required=True)
    env_parser = commands.add_parser('doctor', help='check pinned tools/data; optionally run tiny synthesis and geometry probes')
    env_parser.add_argument('--toolchain', type=Path, default=_default_toolchain())
    env_parser.add_argument('--run-root', type=Path)
    env_parser.add_argument('--probe', action='store_true')
    env_parser.add_argument('--pdk', default=_default_pdk(), choices=list(PROCESSES), help='PDK to check (LibreLane toolchains only)')
    validate = commands.add_parser('validate', help='validate project syntax, elaborated RTL, constraints and pad mapping')
    validate.add_argument('project', type=Path)
    validate.add_argument('--structure-only', action='store_true', help='explicitly limit success to structural schema/path checks')
    validate.add_argument('--toolchain', type=Path, default=_default_toolchain())
    validate.add_argument('--json', type=Path)
    build = commands.add_parser('build', help='snapshot preflight; execute physical flow when adapters and toolchain are available')
    build.add_argument('project', type=Path)
    build.add_argument('--toolchain', type=Path, default=_default_toolchain())
    build.add_argument('--preflight-only', action='store_true', help='stop after preflight validation')
    build.add_argument('--json', action='store_true', help='print only a JSON summary of the run on stdout (progress goes to stderr)')
    pdk_parser = commands.add_parser('pdk', help='install or list pinned open PDKs')
    pdk_commands = pdk_parser.add_subparsers(dest='pdk_command', required=True)
    pdk_install = pdk_commands.add_parser('install', help='fetch and check the pinned version of an open PDK')
    pdk_install.add_argument('name', help='ihp-sg13g2, sky130A or gf180mcuD')
    pdk_install.add_argument('--prefix', type=Path, default=Path(os.environ.get('CHIPAUTO_HOME', '~/.local/share/chipauto')).expanduser() / 'pdks')
    pdk_install.add_argument('--toolchain', type=Path, default=_default_toolchain(),
                             help='toolchain file to add the PDK to (default: CHIPAUTO_TOOLCHAIN)')
    pdk_commands.add_parser('list', help='list the open PDKs ChipAuto can install')
    tc_parser = commands.add_parser('toolchain', help='write toolchain files')
    tc_commands = tc_parser.add_subparsers(dest='toolchain_command', required=True)
    tc_init = tc_commands.add_parser('init', help='find LibreLane, the flow tools and a PDK checkout; write a toolchain TOML')
    tc_init.add_argument('--out', type=Path, required=True)
    tc_init.add_argument('--librelane', type=Path, required=True, help='LibreLane executable')
    tc_init.add_argument('--pdk-root', type=Path, required=True, help='installed PDK (from chipauto pdk install)')
    tc_init.add_argument('--pdk', default=_default_pdk(), choices=list(PROCESSES))
    tc_init.add_argument('--tools', action='append', default=[], help='directory to search for tools (repeatable; default PATH)')
    tc_init.add_argument('--lib', action='append', default=[], help='LD_LIBRARY_PATH entry for the flow (repeatable)')
    tc_init.add_argument('--pythonpath', action='append', default=[], help='PYTHONPATH entry for the flow (repeatable)')
    tc_init.add_argument('--force', action='store_true')
    init_parser = commands.add_parser('init', help='start a project: a working starter design, or your RTL with constraints and pads filled in')
    init_parser.add_argument('directory', type=Path)
    init_parser.add_argument('--target', required=True, choices=['librelane', 'scl_c1d'])
    init_parser.add_argument('--name', help='project name (default: the directory name)')
    init_parser.add_argument('--top', help='top module (required with --rtl)')
    init_parser.add_argument('--rtl', type=Path, action='append', default=[], help='existing Verilog file (repeatable); copied into rtl/')
    init_parser.add_argument('--clock', help='clock port (default: found by name)')
    init_parser.add_argument('--reset', help='reset port (default: found by name)')
    init_parser.add_argument('--reset-active', choices=['high', 'low'])
    init_parser.add_argument('--period-ns', type=float, help='clock period (default 20 for librelane, 100 for scl_c1d)')
    init_parser.add_argument('--pdk', default=_default_pdk(), choices=list(PROCESSES), help='open PDK for the librelane target')
    init_parser.add_argument('--yosys', help='Yosys executable for reading ports (default: PATH, then CHIPAUTO_TOOLCHAIN)')
    init_parser.add_argument('--force', action='store_true', help='write into a directory that is not empty')
    init_parser.add_argument('--json', action='store_true', help='print the files written as JSON')
    report_parser = commands.add_parser('report', help='summarize a run for people: terminal, Markdown or one HTML file')
    report_parser.add_argument('path', type=Path, help='run directory, result.json, chip.toml or project directory (newest run)')
    report_parser.add_argument('--format', choices=['text', 'markdown', 'html', 'json'], default='text')
    report_parser.add_argument('--out', type=Path, help='write to this file instead of the terminal')
    report_parser.add_argument('--verify', action='store_true', help='recompute artifact and evidence hashes')
    report_parser.add_argument('--exit-code', action='store_true', help="exit with the run's own exit code (for CI)")
    agent_parser = commands.add_parser('agent', help='build, read the result, change one implementation setting and retry (rule policy, no model calls)')
    agent_parser.add_argument('project', type=Path, help='project directory or chip.toml; never edited')
    agent_parser.add_argument('--out', type=Path, default=Path('agent-runs'), help='where attempt copies and the log go')
    agent_parser.add_argument('--max-attempts', type=int, default=5)
    agent_parser.add_argument('--allow-floorplan', action='store_true', help='let the policy grow the die')
    agent_parser.add_argument('--toolchain', type=Path, help='default: CHIPAUTO_TOOLCHAIN')
    agent_parser.add_argument('--log', type=Path, help='run log (JSONL); default: in the session directory')
    agent_parser.add_argument('--json', action='store_true', help='print the result as JSON (progress goes to stderr)')
    agent_parser.add_argument('--model-url', help='OpenAI-compatible endpoint of a model to decide instead of the rules, '
                              'for example http://localhost:11434/v1 (Ollama); the rules decide whenever its answer cannot be used')
    agent_parser.add_argument('--model', help='model name at --model-url')
    agent_parser.add_argument('--model-timeout', type=float, default=120.0, help='seconds to wait for each model reply')
    spec_parser = commands.add_parser('spec', help='guided flow: questions to ask, check a spec.toml, create a draft project from it')
    spec_commands = spec_parser.add_subparsers(dest='spec_command', required=True)
    spec_q = spec_commands.add_parser('questions', help='the interview questions, target limits and an example spec')
    spec_q.add_argument('--target', choices=['librelane', 'scl_c1d'])
    spec_q.add_argument('--json', action='store_true')
    spec_check = spec_commands.add_parser('check', help='problems and warnings in a spec.toml')
    spec_check.add_argument('spec', type=Path)
    spec_check.add_argument('--json', action='store_true')
    spec_create = spec_commands.add_parser('create', help='write a draft project (chip.toml, RTL and testbench skeletons) from a spec.toml')
    spec_create.add_argument('spec', type=Path)
    spec_create.add_argument('directory', type=Path)
    spec_create.add_argument('--replace', action='store_true', help='update an existing draft, keeping its RTL and tests')
    spec_create.add_argument('--pdk', default=_default_pdk(), choices=list(PROCESSES))
    spec_create.add_argument('--json', action='store_true')
    mcp_parser = commands.add_parser('mcp', help='Model Context Protocol server on stdio, for AI clients')
    mcp_parser.add_argument('--root', type=Path, default=Path('.'), help='files are read and written only under here')
    mcp_parser.add_argument('--log', type=Path, help='run log (JSONL) of every tool call')
    mcp_parser.add_argument('--toolchain', type=Path, help='default: CHIPAUTO_TOOLCHAIN')
    mcp_parser.add_argument('--allow-spec-changes', action='store_true',
                            help='let attempts change clock, reset, I/O, technology, tests or testbenches')
    ds_parser = commands.add_parser('dataset', help='training data from agent run logs')
    ds_commands = ds_parser.add_subparsers(dest='dataset_command', required=True)
    ds_export = ds_commands.add_parser('export', help='agent logs to chat-format JSONL for fine-tuning')
    ds_export.add_argument('logs', type=Path, nargs='+', help='agent run logs (JSONL)')
    ds_export.add_argument('--out', type=Path, required=True)
    ds_export.add_argument('--val-fraction', type=float, default=0.2)
    ds_export.add_argument('--include-unverified', action='store_true', help='keep changes from sessions that never passed')
    ds_export.add_argument('--include-private', action='store_true', help='keep SCL runs (confidential kit; never publish)')
    ds_score = ds_commands.add_parser('score', help="compare a model's replies with an exported split")
    ds_score.add_argument('data', type=Path, help='train.jsonl or val.jsonl from dataset export')
    ds_score.add_argument('--predictions', type=Path, required=True, help='JSONL rows of {"id": ..., "output": ...}')
    args = parser.parse_args(argv)
    effective_argv = list(sys.argv[1:] if argv is None else argv)
    if args.command == 'dataset':
        from .dataset import export, score
        if args.dataset_command == 'score':
            missing = [str(p) for p in (args.data, args.predictions) if not p.is_file()]
            if missing:
                print(f"chipauto: file not found: {', '.join(missing)}", file=sys.stderr)
                return 2
            print(json.dumps(score(args.data, args.predictions), indent=2))
            return 0
        missing = [str(p) for p in args.logs if not p.is_file()]
        if missing:
            print(f"chipauto: log not found: {', '.join(missing)}", file=sys.stderr)
            return 2
        manifest = export(args.logs, args.out, args.val_fraction, args.include_unverified, args.include_private)
        print(json.dumps({k: manifest[k] for k in ('examples', 'train', 'val', 'kinds', 'answers', 'skipped')}, indent=2))
        if args.include_private:
            print('chipauto: this export includes private SCL runs; keep it private', file=sys.stderr)
        return 0
    if args.command == 'agent':
        return _agent_command(args)
    if args.command == 'spec':
        return _spec_command(args)
    if args.command == 'build' and args.json:
        return _build_json(args, effective_argv)
    if args.command == 'mcp':
        from .agent.mcp import Server
        Server(args.root, args.log, args.allow_spec_changes, toolchain=args.toolchain).serve()
        return 0
    if args.command in ('pdk', 'toolchain'):
        return _install_command(args)
    if args.command == 'init':
        return _init_command(args)
    if args.command == 'report':
        return _report_command(args)
    if getattr(args, 'toolchain', None) is None and args.command in ('doctor', 'build'):
        parser.error('--toolchain is required (or set CHIPAUTO_TOOLCHAIN)')
    try:
        librelane = _librelane_command(args, effective_argv)
        if librelane is not None:
            return librelane
        if args.command == 'doctor':
            toolchain = load_toolchain(args.toolchain)
            build_root = args.run_root or toolchain.path.parent / 'runs'
            protected = (toolchain.path, toolchain.pdk_root, Path(__file__).parent)
            with active_run(build_root, protected, 'environment-gate') as run:
                atomic_write_json(run.path / 'resolved-toolchain.json', toolchain.to_dict())
                shutil.copyfile(toolchain.path, run.path / 'toolchain.toml')
                report = doctor(toolchain, run.path / 'doctor')
                code = report['exit_code']
                if args.probe and code == 0:
                    code = run_probe(toolchain, run.path / 'probe')['exit_code']
                atomic_write_json(run.path / 'result.json', dict(kind='environment-gate', exit_code=code,
                    probe_requested=args.probe, complete=code == 0, chip_build='NOT RUN', signoff_ready=False))
                print(f'Environment gate {"PASS" if code == 0 else "FAILED"}: {run.path}')
                return code

        project = load_project(args.project)

        if args.command == 'validate':
            if args.structure_only:
                toolchain = load_toolchain(args.toolchain) if args.toolchain else None
                report = dict(schema_version=1, kind='structural-validation', structure='PASS',
                              project=project.to_dict(), remaining_checks=list(project.remaining_checks),
                              full_validation='NOT RUN', toolchain_loaded=toolchain is not None,
                              exit_code=0, signoff_ready=False)
                if args.json:
                    atomic_write_json(args.json, report)
                print(json.dumps(report, indent=2, ensure_ascii=True))
                return 0

            if not args.toolchain:
                report = dict(schema_version=1, kind='structural-validation', structure='PASS',
                              project=project.to_dict(), remaining_checks=list(project.remaining_checks),
                              full_validation='NOT RUN', toolchain_loaded=False,
                              exit_code=2, signoff_ready=False, error="full validation needs --toolchain")
                if args.json:
                    atomic_write_json(args.json, report)
                print(json.dumps(report, indent=2, ensure_ascii=True))
                print(f"chipauto: {project.path}: full validation needs --toolchain", file=sys.stderr)
                return 2

            toolchain = load_toolchain(args.toolchain)
            protected = (*project.dependencies, *project.include_dirs, toolchain.path, toolchain.pdk_root, Path(__file__).parent)
            start_time = datetime.now(timezone.utc).isoformat()
            with active_run(project.build_root, protected, 'validation') as run:
                manifest = snapshot_project(project, run.path)
                shutil.copyfile(toolchain.path, run.path / 'toolchain.toml')
                atomic_write_json(run.path / 'resolved-toolchain.json', toolchain.to_dict())

                gates = _validation_stages(project, toolchain, run.path, 'Validation')
                if gates is None:
                    return 130
                toolchain_stage, elab_stage, config_stage, val_rows = gates

                end_time = datetime.now(timezone.utc).isoformat()
                run_manifest_art = write_run_manifest(run.path, project, toolchain, start_time, end_time, effective_argv)

                stages = [StageResult('snapshot', StageStatus.SUCCEEDED, artifacts=(manifest, run_manifest_art)),
                          toolchain_stage, elab_stage, config_stage]

                all_pass = all(
                    s.status == StageStatus.SUCCEEDED and s.checks and all(c.status == CheckStatus.PASS for c in s.checks)
                    for s in (toolchain_stage, elab_stage, config_stage)
                )
                code = 0 if all_pass else 2

                validation_result = {
                    "schema_version": 1,
                    "kind": "validation",
                    "exit_code": code,
                    "complete": code == 0,
                    "stages": [_stage_to_dict(s) for s in stages],
                    "required_checks": ["toolchain", "elaboration", "configuration"],
                    "chip_build": "NOT RUN",
                    "signoff_ready": False,
                }
                atomic_write_json(run.path / 'result.json', validation_result)
                if args.json:
                    atomic_write_json(args.json, validation_result)

                print(f'Validation: {run.path}')
                _print_summary((toolchain_stage, elab_stage, config_stage), val_rows)

                return code

        # build command
        toolchain = load_toolchain(args.toolchain)
        protected = (*project.dependencies, *project.include_dirs, toolchain.path, toolchain.pdk_root, Path(__file__).parent)
        start_time = datetime.now(timezone.utc).isoformat()
        with active_run(project.build_root, protected, 'build') as run:
            manifest = snapshot_project(project, run.path)
            shutil.copyfile(toolchain.path, run.path / 'toolchain.toml')
            atomic_write_json(run.path / 'resolved-toolchain.json', toolchain.to_dict())

            gates = _validation_stages(project, toolchain, run.path, 'Build')
            if gates is None:
                return 130
            toolchain_stage, elab_stage, config_stage, val_rows = gates

            validation_passed = (toolchain_stage.status == StageStatus.SUCCEEDED and
                                 elab_stage.status == StageStatus.SUCCEEDED and
                                 config_stage.status == StageStatus.SUCCEEDED)

            validation_check_ids = {'toolchain', 'elaboration', 'configuration'}
            impl_check_ids = [c for c in project.verification.required_checks if c not in validation_check_ids]

            doc_file = run.path / 'doctor/doctor.json'
            doc_data = json.loads(doc_file.read_text(encoding='utf-8')) if doc_file.is_file() else {}
            is_synthetic = doc_data.get('kind') == 'synthetic-doctor'

            stages: list[StageResult] = [toolchain_stage, elab_stage, config_stage]

            if not validation_passed:
                failed_ancestors = tuple(dict.fromkeys(
                    s.id for s in (toolchain_stage, elab_stage, config_stage)
                    if s.status == StageStatus.FAILED
                ))
                impl_stage = StageResult(
                    'implementation',
                    StageStatus.BLOCKED,
                    failed_ancestors=failed_ancestors,
                    checks=tuple(CheckResult(c, CheckStatus.NOT_RUN) for c in impl_check_ids),
                )
                stages.append(impl_stage)
            elif getattr(args, 'preflight_only', False) or is_synthetic:
                impl_stage = StageResult(
                    'implementation',
                    StageStatus.FAILED,
                    failure_kind='infrastructure',
                    error='physical adapters deferred or synthetic toolchain',
                    checks=tuple(CheckResult(c, CheckStatus.NOT_RUN) for c in impl_check_ids),
                )
                stages.append(impl_stage)
            else:
                profile = load_profile()
                from chipauto.config.pads import build_pad_plan, load_pad_map
                pad_plan_file = run.path / 'pad-plan.json'
                if not pad_plan_file.is_file():
                    snap_pads = run.path / "inputs/project" / project.pads.relative_to(project.directory)
                    pad_config = load_pad_map(snap_pads if snap_pads.is_file() else project.pads)
                    atomic_write_json(pad_plan_file, build_pad_plan(pad_config, profile))

                physical_specs = [
                    technology_stage(project, profile, toolchain, run.path),
                    synthesis_stage(project, profile, toolchain, run.path),
                    pnr_stage(project, profile, toolchain, run.path),
                    assembly_stage(project, profile, toolchain, run.path),
                    drc_stage(project, profile, toolchain, run.path),
                    drc_stage(project, profile, toolchain, run.path, flat=True),
                    lvs_stage(project, profile, toolchain, run.path),
                    presubmit_stage(project, profile, toolchain, run.path),
                    extraction_stage(project, profile, toolchain, run.path),
                    with_parasitic_artifacts(sta_stage(project, profile, toolchain, run.path)),
                    chip_sta_stage(project, profile, toolchain, run.path),
                    rtl_tests_stage(project, profile, toolchain, run.path),
                    routed_tests_stage(project, profile, toolchain, run.path),
                    *project_check_stages(project, profile, toolchain, run.path),
                ]
                physical_summary = execute_stages(run.path, physical_specs, existing_stages=[elab_stage, config_stage])
                if physical_summary.cancelled:
                    cancelled = BuildResult((*stages, *physical_summary.stages), cancelled=True)
                    atomic_write_json(run.path / 'result.json', cancelled.to_dict())
                    print(f'Build cancelled: {run.path}')
                    return 130
                owners = _owned_checks(project)
                stages.extend(_with_owned_checks(stage, owners) for stage in physical_summary.stages)
                # A later stage may have rewritten an earlier stage's files (check
                # scripts are not sandboxed); re-verify before groups judge the
                # evidence and before anything is published from a stage.
                integrity_stage, tampered_stages, verified_hashes = _reverify_recorded_artifacts(
                    run.path, [StageResult('snapshot', StageStatus.SUCCEEDED, artifacts=(manifest,)), *stages])
                if integrity_stage is not None:
                    stages.append(integrity_stage)
                group_stage = evaluate_groups(project, stages, run.path)
                if group_stage is not None:
                    stages.append(group_stage)

                # Publish canonical artifacts only from their producer's verified
                # record, reusing the hash computed above instead of re-hashing.
                artifacts_dir = run.path / "artifacts"
                artifacts_dir.mkdir(parents=True, exist_ok=True)
                art_files: list[Artifact] = []
                canonical_sources = {
                    "artifacts/chip.gds": (f"stages/assembly/{project.top_cell}.gds", "assembly"),
                    "artifacts/chip.cdl": (f"stages/assembly/{project.top_cell}.cdl", "assembly"),
                    "artifacts/mapped.v": ("stages/synthesis/mapped.v", "synthesis"),
                    "artifacts/routed.v": ("stages/pnr/routed.v", "pnr"),
                }
                producer_by_id = {stage.id: stage for stage in stages}
                for destination, (source_rel, producer_id) in canonical_sources.items():
                    if producer_id in tampered_stages:
                        continue
                    producer = producer_by_id.get(producer_id)
                    recorded = next(
                        (item for item in (producer.artifacts if producer else ())
                         if item.path.replace("\\", "/") == source_rel.replace("\\", "/")), None)
                    if recorded is None or verified_hashes.get(recorded.path) != recorded.sha256:
                        continue
                    source = run.path / recorded.path
                    if not source.is_file() or source.stat().st_size == 0:
                        continue
                    shutil.copyfile(source, artifacts_dir / Path(destination).name)
                    art_files.append(Artifact(destination, recorded.sha256))

                # A required check that no stage or group reported stays NOT RUN and keeps the build at exit 2.
                # With none left over, the exit code comes from the stages' own results.
                executed_check_ids = {c.id for s in stages for c in s.checks}
                all_req = tuple(dict.fromkeys((*project.verification.required_checks, *MINIMUM_REQUIRED_CHECKS)))
                remaining_checks = tuple(c for c in all_req if c not in executed_check_ids)
                verification_stage = StageResult(
                    'implementation',
                    StageStatus.FAILED if remaining_checks else StageStatus.SUCCEEDED,
                    failure_kind='infrastructure' if remaining_checks else None,
                    error=f"no stage or group reports: {', '.join(remaining_checks)}" if remaining_checks else None,
                    checks=tuple(CheckResult(c, CheckStatus.NOT_RUN) for c in remaining_checks),
                    artifacts=tuple(art_files),
                )
                stages.append(verification_stage)

            end_time = datetime.now(timezone.utc).isoformat()
            run_manifest_art = write_run_manifest(run.path, project, toolchain, start_time, end_time, effective_argv)

            all_req = tuple(dict.fromkeys((*project.verification.required_checks, 'toolchain', 'elaboration', 'configuration', *MINIMUM_REQUIRED_CHECKS)))
            snapshot_stage = StageResult('snapshot', StageStatus.SUCCEEDED, artifacts=(manifest, run_manifest_art))
            all_stages = [snapshot_stage, *stages]
            result = BuildResult(tuple(all_stages), required_checks=all_req,
                                 signoff_blockers=project.verification.manual_items + (STAND_IN_LIMITATION, 'Physical flow and release qualification pending',))
            atomic_write_json(run.path / 'result.json', result.to_dict())
            print(f'Build recorded (exit {result.exit_code}): {run.path}')
            _print_summary(stages, val_rows)
            return result.exit_code

    except KeyboardInterrupt:
        print('Cancelled', file=sys.stderr)
        return 130
    except Exception as error:
        # Unexpected failures are infrastructure errors, never design exit 1.
        print(f'chipauto: {error}', file=sys.stderr)
        return 2


if __name__ == '__main__':
    raise SystemExit(main())

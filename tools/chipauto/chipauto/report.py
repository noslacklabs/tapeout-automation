"""``chipauto report``: a readable summary of one run, for the terminal, Markdown or a single HTML file.

It reads only what the run recorded (``result.json``, stage evidence, the resolved project and the
toolchain fingerprint), works for every target, and never changes the run. ``--verify`` recomputes
every artifact and evidence hash and reports any file that changed since the run.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
import hashlib
import html
import json
import math
import os
from pathlib import Path, PureWindowsPath
import re
import tomllib
from typing import Any
import uuid

STATUS_ORDER = ("FAIL", "NOT RUN", "WARN", "MANUAL", "NOT APPLICABLE", "PASS")
VERDICTS = {0: "PASS", 1: "FAIL", 2: "INCOMPLETE"}
VERDICT_TEXT = {
    0: "every required check passed",
    1: "the design failed at least one required check",
    2: "at least one required check did not run or a tool failed",
}
VALIDATION_CHECKS = ("toolchain", "elaboration", "configuration")
PROTECTED_DIRS = ("artifacts", "stages", "inputs", "doctor", "probe")
PROTECTED_FILES = (
    "result.json", "execution.json", "run-manifest.json", "input-manifest.json",
    "resolved-project.json", "resolved-toolchain.json", "toolchain.toml", "pad-plan.json", ".active.lock",
)
_SHA256_RE = re.compile(r"[a-f0-9]{64}")


class ReportError(ValueError):
    pass


def find_run(path: Path) -> Path:
    """A run directory from a run, its result.json, a chip.toml or a project directory (newest run)."""
    path = Path(path).absolute()
    if path.is_file() and path.name == "result.json":
        return path.parent
    if (path / "result.json").is_file():
        return path
    chip = path if path.is_file() else path / "chip.toml"
    if not chip.is_file():
        raise ReportError(f"{path}: not a run directory, result.json, chip.toml or project directory")
    try:
        raw = tomllib.loads(chip.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as error:
        raise ReportError(f"{chip}: cannot read TOML: {error}") from error
    if not isinstance(raw, dict):
        raise ReportError(f"{chip}: invalid TOML root")
    build = raw.get("build", {})
    if not isinstance(build, dict):
        raise ReportError(f"{chip}: build must be a table")
    root = chip.parent / str(build.get("root", "builds"))
    runs = sorted((p for p in root.glob("run-*") if (p / "result.json").is_file()), key=lambda p: p.name)
    if not runs:
        raise ReportError(f"no finished runs under {root}")
    return runs[-1]


def _json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def _sha256(path: Path) -> str | None:
    if not path.is_file():
        return None
    digest = hashlib.sha256()
    try:
        with path.open("rb") as handle:
            for block in iter(lambda: handle.read(1 << 20), b""):
                digest.update(block)
    except OSError:
        return None
    return digest.hexdigest()


def _valid_sha(value: Any) -> bool:
    return isinstance(value, str) and bool(_SHA256_RE.fullmatch(value))


def _run_file(run: Path, rel: Any) -> Path:
    """Resolve a run-relative path and reject absolute, drive, traversal or symlink escapes."""
    if not isinstance(rel, str) or not rel or "\0" in rel:
        raise ReportError(f"invalid recorded path: {rel!r}")
    path = Path(rel)
    win = PureWindowsPath(rel)
    if path.is_absolute() or win.is_absolute() or win.drive or ".." in path.parts or ".." in win.parts:
        raise ReportError(f"recorded path escapes run: {rel!r}")
    run_root = run.resolve()
    target = (run_root / path).resolve()
    if not target.is_relative_to(run_root):
        raise ReportError(f"recorded path escapes run: {rel!r}")
    return target


def _add_unique(items: list[str], value: str) -> None:
    if value not in items:
        items.append(value)


def _kit_roots(run: Path) -> list[Path]:
    roots: list[Path] = []
    tc = _json(run / "resolved-toolchain.json")
    if isinstance(tc, dict) and isinstance(tc.get("pdk_root"), str) and tc["pdk_root"].strip():
        roots.append(Path(tc["pdk_root"]).expanduser().resolve())
    toml_path = run / "toolchain.toml"
    if toml_path.is_file():
        try:
            raw = tomllib.loads(toml_path.read_text(encoding="utf-8"))
        except (OSError, tomllib.TOMLDecodeError):
            raw = {}
        root_val = raw.get("pdk", {}).get("root") if isinstance(raw.get("pdk"), dict) else None
        if isinstance(root_val, str) and root_val.strip():
            candidate = Path(root_val).expanduser()
            if candidate.is_absolute():
                roots.append(candidate.resolve())
    return list(dict.fromkeys(roots))


def _inside_kit_area(run: Path, target: Path) -> bool:
    """True if target is inside a recorded PDK root or its parent (when outside the run's tree)."""
    run_root = run.resolve()
    for kit in _kit_roots(run_root):
        if target.is_relative_to(kit):
            return True
        parent = kit.parent
        if parent != parent.parent and not run_root.is_relative_to(parent) and target.is_relative_to(parent):
            return True
    return False


@dataclass
class Report:
    run: Path
    result: dict
    project: dict
    checks: list[dict] = field(default_factory=list)       # every check with its stage
    problems: list[dict] = field(default_factory=list)     # required checks not PASS/MANUAL, and WARNs
    timing: list[dict] = field(default_factory=list)
    design: dict = field(default_factory=dict)
    tools: dict = field(default_factory=dict)
    artifacts: list[dict] = field(default_factory=list)
    changed: list[str] | None = None                       # set by verify
    integrity_problems: list[str] = field(default_factory=list)
    verified: bool = False

    @property
    def recorded_exit_code(self) -> int:
        raw = self.result.get("exit_code", 2)
        if isinstance(raw, bool) or not isinstance(raw, int):
            return 2
        return raw

    @property
    def exit_code(self) -> int:
        recorded = self.recorded_exit_code
        if recorded not in (0, 1, 2, 130):
            return 2
        if self.verified and (self.changed or self.integrity_problems):
            return 2
        if recorded == 0 and self.integrity_problems:
            return 2
        return recorded

    @property
    def verdict(self) -> str:
        if self.result.get("cancelled"):
            return "CANCELLED" if self.exit_code == 130 else "INCOMPLETE"
        return VERDICTS.get(self.exit_code, "INCOMPLETE")

    @property
    def integrity(self) -> str:
        return "FAIL" if (self.integrity_problems or self.changed) else "PASS"


def _timing(run: Path) -> list[dict]:
    rows = []
    for summary in sorted(run.glob("stages/**/summary.txt")):
        data: dict[str, Any] = {}
        for line in summary.read_text(encoding="utf-8", errors="replace").splitlines():
            parts = line.split()
            if len(parts) == 3 and parts[0] == "clock":
                data["clock"] = parts[1]
                try:
                    period_val = float(parts[2])
                    if not math.isfinite(period_val) or period_val <= 0:
                        data["period_ns"] = None
                    else:
                        data["period_ns"] = period_val * 1e9 if period_val < 1e-3 else period_val
                except ValueError:
                    data["period_ns"] = None
            elif len(parts) == 2:
                try:
                    data[parts[0]] = float(parts[1])
                except ValueError:
                    pass
        if "setup_ws_s" not in data:
            continue
        setup_ns, hold_ns = data["setup_ws_s"] * 1e9, data.get("hold_ws_s", float("nan")) * 1e9
        period = data.get("period_ns")
        vio_sum = sum(data.get(k, 0) for k in ("setup_vio", "hold_vio", "slew_vio", "cap_vio", "fanout_vio"))
        violations = int(vio_sum) if math.isfinite(vio_sum) else None
        row = {"corner": summary.parent.name, "clock": data.get("clock"), "period_ns": period,
               "setup_ns": setup_ns, "hold_ns": hold_ns,
               "violations": violations,
               "fmax_mhz": 1000.0 / (period - setup_ns) if period and period - setup_ns > 0 else None}
        rows.append(row)
    return rows


def _design(run: Path) -> dict:
    """Size figures where the flow recorded them (LibreLane's final metrics)."""
    metrics = _json(run / "stages/librelane/runs/chipauto/final/metrics.json")
    if not isinstance(metrics, dict):
        return {}
    get = metrics.get
    out = {}
    if get("design__die__area") is not None:
        out["die_area_um2"] = get("design__die__area")
    if get("design__core__area") is not None:
        out["core_area_um2"] = get("design__core__area")
    count, fill = get("design__instance__count"), get("design__instance__count__class:fill_cell", 0) or 0
    if count is not None:
        out["cells"] = int(count - fill)
    std = get("design__instance__area__stdcell")  # LibreLane counts fill cells separately
    if std is not None and get("design__core__area"):
        out["utilization_pct"] = 100.0 * std / get("design__core__area")
    if get("power__total") is not None:
        out["power_mw"] = 1000.0 * get("power__total")
    if get("route__wirelength") is not None:
        out["wirelength_um"] = get("route__wirelength")
    return out


def _nonneg_int(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


def _check_execution_record(run: Path, result: dict, integrity: list[str]) -> None:
    exec_path = run / "execution.json"
    if not exec_path.exists():
        return
    execution = _json(exec_path)
    if not isinstance(execution, dict):
        integrity.append("execution.json is unreadable or not an object")
        return
    recorded = result.get("exit_code", 2)
    if execution.get("cancelled") is True and (result.get("cancelled") is not True or recorded == 0):
        integrity.append("execution.json records cancelled=true, contradicting result.json")
    if execution.get("complete") is False and (recorded == 0 or result.get("complete") is True):
        integrity.append("execution.json records complete=false, contradicting result.json")
    exec_stages = execution.get("stages")
    if not isinstance(exec_stages, list):
        integrity.append("execution.json stages field is not a list")
        return
    result_by_id = {s.get("id"): s for s in result.get("stages", []) if isinstance(s, dict)}
    for item in exec_stages:
        if not isinstance(item, dict) or not isinstance(item.get("id"), str):
            integrity.append("execution.json contains an invalid stage entry")
            continue
        stage_id = item["id"]
        if stage_id not in result_by_id:
            integrity.append(f"stage {stage_id!r} in execution.json is missing from result.json")
        elif item.get("status") != result_by_id[stage_id].get("status"):
            integrity.append(
                f"stage {stage_id!r} status differs between execution.json "
                f"({item.get('status')!r}) and result.json ({result_by_id[stage_id].get('status')!r})"
            )


def _check_summary_figures(run: Path, checks_by_id: dict[str, dict], integrity: list[str]) -> None:
    for check_id in ("drc", "drc_flat"):
        row = checks_by_id.get(check_id)
        if not row or row.get("status") != "PASS":
            continue
        summary_path = run / "stages" / check_id / "drc-summary.json"
        if summary_path.is_file():
            summary = _json(summary_path)
            if not isinstance(summary, dict):
                integrity.append(f"{check_id}: drc-summary.json is unreadable")
            else:
                markers = _nonneg_int(summary.get("markers"))
                violated = _nonneg_int(summary.get("violated_categories"))
                if markers != 0 or violated != 0:
                    integrity.append(
                        f"{check_id}: PASS contradicts drc-summary.json "
                        f"(markers={summary.get('markers')!r}, violated_categories={summary.get('violated_categories')!r})"
                    )

    lvs_row = checks_by_id.get("lvs")
    if lvs_row and lvs_row.get("status") == "PASS":
        summary_path = run / "stages/lvs/lvs-summary.json"
        if summary_path.is_file():
            summary = _json(summary_path)
            if not isinstance(summary, dict):
                integrity.append("lvs: lvs-summary.json is unreadable")
            elif summary.get("match") is not True or not isinstance(summary.get("problems"), list) or summary["problems"]:
                integrity.append("lvs: PASS contradicts lvs-summary.json")

    metrics_path = run / "stages/librelane/runs/chipauto/final/metrics.json"
    if metrics_path.is_file():
        metrics = _json(metrics_path)
        if not isinstance(metrics, dict):
            integrity.append("metrics.json is unreadable")
        else:
            metric_rules = (
                ("drc", ("klayout__drc_error__count", "magic__drc_error__count")),
                ("lvs", ("design__lvs_error__count",)),
                ("routing", ("route__drc_errors",)),
                ("power_connectivity", ("design__power_grid_violation__count",)),
            )
            for check_id, keys in metric_rules:
                row = checks_by_id.get(check_id)
                if not row or row.get("status") != "PASS":
                    continue
                for key in keys:
                    value = metrics.get(key)
                    if value is None:
                        continue
                    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value != 0:
                        integrity.append(f"{check_id}: PASS contradicts metrics.json ({key}={value!r})")

    timing_ids = ("timing_setup", "timing_hold", "timing_limits")
    if any((checks_by_id.get(i) or {}).get("status") in ("PASS", "FAIL") for i in timing_ids):
        timing_keys = {"setup_ws_s", "hold_ws_s", "setup_vio", "hold_vio", "slew_vio", "cap_vio", "fanout_vio", "done"}
        for summary_path in sorted(run.glob("stages/**/summary.txt")):
            corner = summary_path.parent.name
            data: dict[str, float] = {}
            bad_numeric = False
            for line in summary_path.read_text(encoding="utf-8", errors="replace").splitlines():
                parts = line.split()
                if len(parts) == 2 and parts[0] in timing_keys:
                    try:
                        data[parts[0]] = float(parts[1])
                    except ValueError:
                        integrity.append(f"timing: {corner}/summary.txt has non-numeric {parts[0]} ({parts[1]!r})")
                        bad_numeric = True
            if bad_numeric:
                continue
            if "done" not in data or data["done"] != 1:
                integrity.append(f"timing: {corner}/summary.txt is incomplete (done={data.get('done')!r})")
            if (checks_by_id.get("timing_setup") or {}).get("status") in ("PASS", "FAIL") and "setup_ws_s" not in data:
                integrity.append(f"timing_setup: {corner}/summary.txt missing setup_ws_s")
                continue
            if "setup_ws_s" not in data:
                continue
            if (checks_by_id.get("timing_setup") or {}).get("status") == "PASS":
                ws, vio = data["setup_ws_s"], data.get("setup_vio", 0.0)
                if not math.isfinite(ws) or abs(ws) >= 1e20 or ws < 0 or not math.isfinite(vio) or vio > 0:
                    integrity.append(f"timing_setup: PASS contradicts {corner}/summary.txt (setup_ws_s={ws!r}, setup_vio={vio!r})")
            if (checks_by_id.get("timing_hold") or {}).get("status") == "PASS" and "hold_ws_s" in data:
                ws, vio = data["hold_ws_s"], data.get("hold_vio", 0.0)
                if not math.isfinite(ws) or abs(ws) >= 1e20 or ws < 0 or not math.isfinite(vio) or vio > 0:
                    integrity.append(f"timing_hold: PASS contradicts {corner}/summary.txt (hold_ws_s={ws!r}, hold_vio={vio!r})")
            if (checks_by_id.get("timing_limits") or {}).get("status") == "PASS":
                for key in ("slew_vio", "cap_vio", "fanout_vio"):
                    vio = data.get(key, 0.0)
                    if not math.isfinite(vio) or vio > 0:
                        integrity.append(f"timing_limits: PASS contradicts {corner}/summary.txt ({key}={vio!r})")


def _verify_manifests(run: Path, changed: list[str], integrity: list[str]) -> None:
    input_manifest_path = run / "input-manifest.json"
    if input_manifest_path.is_file():
        rows = _json(input_manifest_path)
        if not isinstance(rows, list):
            integrity.append("input-manifest.json is unreadable or not a list")
        else:
            for row in rows:
                if not isinstance(row, dict) or not isinstance(row.get("snapshot"), str):
                    integrity.append("input-manifest.json contains an invalid entry")
                    continue
                rel, digest = row["snapshot"], row.get("sha256")
                try:
                    target = _run_file(run, rel)
                except ReportError as error:
                    integrity.append(str(error))
                    _add_unique(changed, rel)
                    continue
                if not _valid_sha(digest):
                    integrity.append(f"input-manifest.json entry for {rel!r} lacks a valid SHA-256")
                    _add_unique(changed, rel)
                elif _sha256(target) != digest:
                    _add_unique(changed, rel)

    run_manifest_path = run / "run-manifest.json"
    if run_manifest_path.is_file():
        manifest = _json(run_manifest_path)
        if not isinstance(manifest, dict):
            integrity.append("run-manifest.json is unreadable or not an object")
            return
        pairs = (
            ("input_manifest_sha256", "input-manifest.json"),
            ("toolchain_sha256", "toolchain.toml"),
        )
        for key, rel in pairs:
            expected = manifest.get(key)
            if expected is None:
                continue
            if not _valid_sha(expected):
                integrity.append(f"run-manifest.json {key} is not a valid SHA-256")
                _add_unique(changed, rel)
            elif _sha256(run / rel) != expected:
                _add_unique(changed, rel)


def _check_result_integrity(run: Path, result: dict, report: Report, verify: bool) -> None:
    integrity = report.integrity_problems
    raw_exit = result.get("exit_code", 2)
    if isinstance(raw_exit, bool) or not isinstance(raw_exit, int):
        integrity.append(f"exit_code must be an integer, got {raw_exit!r}")
        raw_exit = 2
    if result.get("signoff_ready") is True:
        integrity.append("signoff_ready is true; this version never produces signoff-ready runs")
    if result.get("cancelled") is True and raw_exit != 130:
        integrity.append(f"cancelled run claims exit_code {raw_exit} instead of 130")
    if raw_exit == 0 and result.get("complete") is False:
        integrity.append("result claims exit_code 0 with complete=false")
    if raw_exit == 0 and "automated_verification" in result and result.get("automated_verification") != "PASS":
        integrity.append(f"result claims exit_code 0 with automated_verification={result.get('automated_verification')!r}")

    stages = result.get("stages", [])
    stage_ids = [s.get("id") for s in stages]
    if raw_exit == 0 and not stages:
        integrity.append("result claims exit_code 0 with no stages")
    if len(set(stage_ids)) != len(stage_ids):
        integrity.append("duplicate stage id in result.json")

    check_ids = [c["id"] for c in report.checks]
    if len(set(check_ids)) != len(check_ids):
        integrity.append("duplicate check id in result.json")

    required_raw = result.get("required_checks", [])
    required = set(required_raw) if isinstance(required_raw, list) else set()
    if result.get("kind") == "validation":
        for gate in VALIDATION_CHECKS:
            if gate not in required:
                integrity.append(f"validation run dropped required gate {gate!r}")
    if result.get("kind") == "build" and raw_exit == 0 and not required:
        integrity.append("build run claims exit_code 0 with empty required_checks")

    by_id: dict[str, dict] = {}
    for check in report.checks:
        by_id.setdefault(check["id"], check)
    for missing in sorted(required - set(by_id)):
        integrity.append(f"missing required check {missing!r}")

    for check in report.checks:
        if check.get("status") == "PASS" and not check.get("evidence"):
            integrity.append(f"check {check['id']!r}: PASS without evidence")

    if raw_exit == 0:
        for stage in stages:
            if stage.get("status") in ("failed", "blocked", "cancelled"):
                integrity.append(f"result claims exit_code 0 while stage {stage.get('id')!r} is {stage.get('status')!r}")
            if stage.get("failure_kind") in ("design", "infrastructure", "configuration"):
                integrity.append(f"result claims exit_code 0 while stage {stage.get('id')!r} has failure_kind={stage.get('failure_kind')!r}")
            if stage.get("failed_ancestors"):
                integrity.append(f"result claims exit_code 0 while stage {stage.get('id')!r} has failed_ancestors")
        for check in report.checks:
            if check.get("status") == "FAIL":
                integrity.append(f"result claims exit_code 0 while check {check['id']!r} is FAIL")
            elif check["required"] and check.get("status") != "PASS":
                integrity.append(f"result claims exit_code 0 while required check {check['id']!r} is {check.get('status')!r}")

    recorded: list[tuple[Any, Any]] = []
    for stage in stages:
        for art in stage.get("artifacts", []):
            if isinstance(art, dict):
                recorded.append((art.get("path"), art.get("sha256")))
    for check in report.checks:
        for ev in check.get("evidence", []):
            if isinstance(ev, dict):
                recorded.append((ev.get("path"), ev.get("sha256")))

    seen_hashes: dict[str, str] = {}
    changed: list[str] = []
    for rel, digest in recorded:
        label = str(rel)
        try:
            target = _run_file(run, rel)
        except ReportError as error:
            integrity.append(str(error))
            if verify:
                _add_unique(changed, label)
            continue
        if _valid_sha(digest):
            previous = seen_hashes.get(rel)
            if previous is not None and previous != digest:
                integrity.append(f"contradictory SHA-256 hashes recorded for {rel!r}")
                if verify:
                    _add_unique(changed, label)
                continue
            seen_hashes[rel] = digest
            if verify and _sha256(target) != digest:
                _add_unique(changed, label)
        elif digest is not None and digest != "":
            integrity.append(f"invalid SHA-256 recorded for {rel!r}")
            if verify:
                _add_unique(changed, label)
        else:
            integrity.append(f"missing SHA-256 hash recorded for {rel!r}")
            if verify:
                _add_unique(changed, label)

    _check_execution_record(run, result, integrity)
    _check_summary_figures(run, by_id, integrity)
    if verify:
        _verify_manifests(run, changed, integrity)
        report.changed = changed


def write_report(report: Report, out: Path, fmt: str = "text") -> Path:
    """Write a rendered report without overwriting run evidence or entering a PDK/kit folder."""
    if fmt not in RENDERERS:
        raise ReportError(f"unknown report format: {fmt!r}")
    run = report.run.resolve()
    target = Path(out).expanduser().resolve()
    if target.is_dir():
        raise ReportError(f"{target}: output path is a directory")
    if _inside_kit_area(run, target):
        raise ReportError(f"{target}: refusing to write a report inside the PDK/kit folder or its parent")
    if target == run:
        raise ReportError(f"{target}: refusing to overwrite the run directory")
    for name in PROTECTED_DIRS:
        if target.is_relative_to(run / name):
            raise ReportError(f"{target}: refusing to write inside run evidence directory {name}/")
    for name in PROTECTED_FILES:
        if target == run / name:
            raise ReportError(f"{target}: refusing to overwrite run record {name}")
    for stage in report.result.get("stages", []):
        if not isinstance(stage, dict):
            continue
        for art in stage.get("artifacts", []):
            if isinstance(art, dict) and art.get("path") is not None:
                try:
                    if target == _run_file(run, art["path"]):
                        raise ReportError(f"{target}: refusing to overwrite recorded artifact {art['path']}")
                except ReportError as error:
                    if "refusing to overwrite" in str(error):
                        raise
        for check in stage.get("checks", []):
            if not isinstance(check, dict):
                continue
            for ev in check.get("evidence", []):
                if isinstance(ev, dict) and ev.get("path") is not None:
                    try:
                        if target == _run_file(run, ev["path"]):
                            raise ReportError(f"{target}: refusing to overwrite recorded evidence {ev['path']}")
                    except ReportError as error:
                        if "refusing to overwrite" in str(error):
                            raise

    text = RENDERERS[fmt](report)
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name(f".{target.name}.{uuid.uuid4().hex}.tmp")
    try:
        with temporary.open("x", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, target)
    except OSError as error:
        raise ReportError(f"{target}: cannot write report: {error}") from error
    finally:
        temporary.unlink(missing_ok=True)
    return target


def build_report(path: Path, verify: bool = False) -> Report:
    run = find_run(path)
    result = _json(run / "result.json")
    if not isinstance(result, dict) or not isinstance(result.get("stages"), list):
        raise ReportError(f"{run}/result.json is missing or not a ChipAuto result")
    for stage in result["stages"]:
        if not isinstance(stage, dict) or not isinstance(stage.get("checks", []), list) or not isinstance(stage.get("artifacts", []), list):
            raise ReportError(f"{run}/result.json contains a malformed stage entry")
    project = _json(run / "resolved-project.json")
    if not isinstance(project, dict):
        project = {}
    report = Report(run, result, project, verified=verify)
    required_raw = result.get("required_checks", [])
    required = set(required_raw) if isinstance(required_raw, list) else set()
    for stage in result.get("stages", []):
        for check in stage.get("checks", []):
            if not isinstance(check, dict) or not isinstance(check.get("id"), str):
                raise ReportError(f"{run}/result.json contains a malformed check entry")
            row = {**check, "stage": stage.get("id"), "required": check.get("id") in required,
                   "stage_error": stage.get("error"), "failed_ancestors": stage.get("failed_ancestors", [])}
            report.checks.append(row)
            if (row["required"] and row["status"] not in ("PASS", "MANUAL", "NOT APPLICABLE")) or row["status"] == "WARN":
                report.problems.append(row)
    present = {c["id"] for c in report.checks}
    for missing in sorted(required - present):
        report.problems.append({"id": missing, "status": "NOT RUN", "stage": None, "required": True,
                                "message": "no stage produced this required check", "evidence": []})
    report.problems.sort(key=lambda c: STATUS_ORDER.index(c["status"]) if c["status"] in STATUS_ORDER else 0)
    report.timing = _timing(run)
    report.design = _design(run)
    fingerprint = _json(run / "stages/toolchain/fingerprint.json") or {}
    if isinstance(fingerprint, dict):
        for name, info in (fingerprint.get("tools") or {}).items():
            if isinstance(info, dict) and info.get("version"):
                report.tools[name] = info["version"].split(" (")[0].split(" compiled")[0]
        if isinstance(fingerprint.get("librelane"), dict):
            report.tools["librelane"] = fingerprint["librelane"].get("version_output", "")
    seen: set[str] = set()
    for stage in result.get("stages", []):
        for art in stage.get("artifacts", []):
            if not isinstance(art, dict) or not isinstance(art.get("path"), str):
                raise ReportError(f"{run}/result.json contains a malformed artifact entry")
            if art["path"] in seen:
                continue
            seen.add(art["path"])
            try:
                file = _run_file(run, art["path"])
                size = file.stat().st_size if file.is_file() else None
            except ReportError:
                size = None
            report.artifacts.append({"path": art["path"], "sha256": art.get("sha256"),
                                     "bytes": size, "final": art["path"].startswith("artifacts/")})
    _check_result_integrity(run, result, report, verify)
    return report


# ---------------------------------------------------------------- rendering helpers

def _duration(result: dict) -> str:
    try:
        seconds = (datetime.fromisoformat(result["finished"]) - datetime.fromisoformat(result["started"])).total_seconds()
    except (KeyError, TypeError, ValueError):
        return "unknown"
    return f"{seconds / 60:.1f} min" if seconds >= 120 else f"{seconds:.0f} s"


def _counts(report: Report) -> str:
    required = [c for c in report.checks if c["required"]]
    tally: dict[str, int] = {}
    for c in required:
        tally[c["status"]] = tally.get(c["status"], 0) + 1
    missing = sum(1 for p in report.problems if p.get("stage") is None)
    if missing:
        tally["NOT RUN"] = tally.get("NOT RUN", 0) + missing
    return ", ".join(f"{n} {s}" for s, n in sorted(tally.items(), key=lambda kv: STATUS_ORDER.index(kv[0]) if kv[0] in STATUS_ORDER else 0))


def _headline(report: Report) -> str:
    name = report.project.get("name") or report.result.get("project") or report.run.parent.parent.name
    return (f"{name}: {report.verdict} (exit {report.exit_code}), {VERDICT_TEXT.get(report.exit_code, '')}. "
            f"Required checks: {_counts(report)}.")


def _facts(report: Report) -> list[tuple[str, str]]:
    # SCL runs keep these three in run-manifest.json instead of result.json.
    manifest = _json(report.run / "run-manifest.json")
    manifest = manifest if isinstance(manifest, dict) else {}
    r = {"started": manifest.get("start_time"), "finished": manifest.get("end_time"),
         "chipauto": manifest.get("chipauto_version"), **report.result}
    started = str(r["started"] or "").replace("T", " ")[:19]
    rows = [("Target", f"{r.get('target', 'scl_c1d')} / {r.get('pdk', report.project.get('pdk', ''))}".rstrip(" /")),
            ("Top module", str(report.project.get("top", ""))),
            ("Run", report.run.name), ("Started", f"{started} UTC" if started else "unknown"),
            ("Duration", _duration(r)), ("chipauto", str(r["chipauto"] or "unknown")),
            ("Signoff ready", "yes" if r.get("signoff_ready") else "no")]
    d = report.design
    if "cells" in d:
        rows.append(("Cells (no fill)", f"{d['cells']}"))
    if "die_area_um2" in d:
        rows.append(("Die area", f"{d['die_area_um2']:,.0f} µm²"))
    if "utilization_pct" in d:
        rows.append(("Core utilization", f"{d['utilization_pct']:.1f} %"))
    if "power_mw" in d:
        rows.append(("Power (typ, from flow)", f"{d['power_mw']:.3f} mW"))
    worst = [t for t in report.timing if t["fmax_mhz"]]
    if worst:
        w = min(worst, key=lambda t: t["fmax_mhz"])
        rows.append(("Fmax estimate", f"{w['fmax_mhz']:.1f} MHz ({w['corner']}; period minus worst setup slack)"))
    if report.changed is not None:
        rows.append(("Evidence hashes", "all match" if not report.changed else f"{len(report.changed)} file(s) changed since the run"))
    if report.integrity_problems:
        rows.append(("Integrity", f"{len(report.integrity_problems)} problem(s)"))
    return rows


def _fmt(value: float | None, digits: int = 3) -> str:
    return "n/a" if value is None or value != value else f"{value:.{digits}f}"


def _evidence(check: dict) -> str:
    ev = check.get("evidence") or []
    return ev[0]["path"] if ev else ""


# ---------------------------------------------------------------- text

def render_text(report: Report) -> str:
    out = [_headline(report), ""]
    width = max(len(k) for k, _ in _facts(report))
    out += [f"  {k.ljust(width)}  {v}" for k, v in _facts(report)]
    if report.problems:
        out += ["", "Needs attention:"]
        for p in report.problems:
            out.append(f"  {p['status']:<8} {p['id']}: {p.get('message') or p.get('stage_error') or ''}")
            if p.get("failed_ancestors"):
                out.append(f"           blocked by: {', '.join(p['failed_ancestors'])}")
            if _evidence(p):
                out.append(f"           see {_evidence(p)}")
    if report.changed:
        out += ["", "Changed since the run:", *(f"  {c}" for c in report.changed)]
    if report.integrity_problems:
        out += ["", "Integrity problems:", *(f"  - {p}" for p in report.integrity_problems)]
    if report.timing:
        out += ["", "Timing (ns):", f"  {'corner':<20} {'setup slack':>11} {'hold slack':>10} {'violations':>10} {'Fmax MHz':>9}"]
        out += [f"  {t['corner']:<20} {_fmt(t['setup_ns']):>11} {_fmt(t['hold_ns']):>10} {'n/a' if t['violations'] is None else t['violations']:>10} {_fmt(t['fmax_mhz'], 1):>9}"
                for t in report.timing]
    out += ["", "Checks:"]
    stage = None
    for c in report.checks:
        if c["stage"] != stage:
            stage = c["stage"]
            out.append(f"  [{stage}]")
        mark = "" if c["required"] else " (not required)"
        out.append(f"    {c['status']:<8} {c['id']}{mark}: {c.get('message') or ''}")
    blockers = report.result.get("signoff_blockers") or []
    manual = report.project.get("manual_items") or []
    if blockers:
        out += ["", "Signoff blockers:", *(f"  - {b}" for b in blockers)]
    if manual:
        out += ["", "Manual review items:", *(f"  - {m}" for m in manual)]
    finals = [a for a in report.artifacts if a["final"]]
    if finals:
        out += ["", "Artifacts:", *(f"  {a['path']}  {(a['bytes'] or 0) / 1024:.0f} KiB  sha256 {str(a['sha256'])[:12]}" for a in finals)]
    if report.tools:
        out += ["", "Tools: " + "; ".join(f"{k} {v}" for k, v in report.tools.items())]
    return "\n".join(out) + "\n"


# ---------------------------------------------------------------- Markdown

def _md(text: Any) -> str:
    return str(text).replace("|", "\\|").replace("\n", " ")


def render_markdown(report: Report) -> str:
    out = [f"# {_md(report.project.get('name') or report.run.name)}: {report.verdict}", "", _md(_headline(report)), "",
           "| | |", "|---|---|", *(f"| {k} | {_md(v)} |" for k, v in _facts(report))]
    if report.problems:
        out += ["", "## Needs attention", "", "| Status | Check | Detail | Evidence |", "|---|---|---|---|"]
        out += [f"| {p['status']} | `{p['id']}` | {_md(p.get('message') or p.get('stage_error') or '')}"
                f"{' (blocked by ' + ', '.join(p['failed_ancestors']) + ')' if p.get('failed_ancestors') else ''} | {_md(_evidence(p))} |"
                for p in report.problems]
    if report.changed:
        out += ["", "## Changed since the run", "", *(f"- `{c}`" for c in report.changed)]
    if report.integrity_problems:
        out += ["", "## Integrity problems", "", *(f"- {_md(p)}" for p in report.integrity_problems)]
    if report.timing:
        out += ["", "## Timing", "", "| Corner | Setup slack (ns) | Hold slack (ns) | Violations | Fmax (MHz) |", "|---|---:|---:|---:|---:|"]
        out += [f"| {t['corner']} | {_fmt(t['setup_ns'])} | {_fmt(t['hold_ns'])} | {t['violations']} | {_fmt(t['fmax_mhz'], 1)} |" for t in report.timing]
    out += ["", "## Checks", "", "| Stage | Check | Status | Detail |", "|---|---|---|---|"]
    out += [f"| {c['stage']} | `{c['id']}`{'' if c['required'] else ' (not required)'} | {c['status']} | {_md(c.get('message') or '')} |"
            for c in report.checks]
    for title, items in (("Signoff blockers", report.result.get("signoff_blockers") or []),
                         ("Manual review items", report.project.get("manual_items") or [])):
        if items:
            out += ["", f"## {title}", "", *(f"- {_md(i)}" for i in items)]
    finals = [a for a in report.artifacts if a["final"]]
    if finals:
        out += ["", "## Artifacts", "", "| File | Size | SHA-256 |", "|---|---:|---|"]
        out += [f"| `{a['path']}` | {(a['bytes'] or 0) / 1024:.0f} KiB | `{str(a['sha256'])[:16]}` |" for a in finals]
    if report.tools:
        out += ["", "Tools: " + "; ".join(f"{_md(k)} {_md(v)}" for k, v in report.tools.items())]
    return "\n".join(out) + "\n"


# ---------------------------------------------------------------- HTML

_CSS = """
body{font:14px/1.45 system-ui,-apple-system,Segoe UI,sans-serif;max-width:1100px;margin:2rem auto;padding:0 1rem;color:#1d1d1f}
h1{font-size:1.5rem;margin:.2rem 0}h2{font-size:1.1rem;margin-top:2rem;border-bottom:1px solid #ddd;padding-bottom:.2rem}
table{border-collapse:collapse;width:100%;margin:.5rem 0}td,th{border-bottom:1px solid #eee;padding:.3rem .5rem;text-align:left;vertical-align:top}
th{background:#f6f6f7;font-weight:600}td.n{text-align:right;font-variant-numeric:tabular-nums}
code{font:12px ui-monospace,Menlo,monospace}.s{font-weight:600;white-space:nowrap}
.PASS{color:#1a7f37}.FAIL{color:#cf222e}.NOT.RUN,.INCOMPLETE,.CANCELLED{color:#9a6700}.WARN{color:#9a6700}.MANUAL{color:#57606a}
.banner{padding:.8rem 1rem;border-radius:8px;margin:1rem 0;background:#f6f6f7}
.banner.PASS{background:#dafbe1}.banner.FAIL{background:#ffebe9}.banner.INCOMPLETE,.banner.CANCELLED{background:#fff8c5}
.muted{color:#57606a}
"""


def _h(text: Any) -> str:
    return html.escape(str(text))


def _status(status: str) -> str:
    return f'<span class="s {_h(status)}">{_h(status)}</span>'


def render_html(report: Report) -> str:
    name = report.project.get("name") or report.run.name
    parts = [f"<!DOCTYPE html><html lang=\"en\"><head><meta charset=\"utf-8\"><title>{_h(name)}: {_h(report.verdict)}</title>",
             f"<style>{_CSS}</style></head><body>",
             f"<h1>{_h(name)}</h1><div class=\"banner {_h(report.verdict)}\">{_status(report.verdict)} "
             f"(exit {report.exit_code}): {_h(VERDICT_TEXT.get(report.exit_code, ''))}. Required checks: {_h(_counts(report))}.</div>",
             "<table>", *(f"<tr><th>{_h(k)}</th><td>{_h(v)}</td></tr>" for k, v in _facts(report)), "</table>"]
    if report.problems:
        parts += ["<h2>Needs attention</h2><table><tr><th>Status</th><th>Check</th><th>Detail</th><th>Evidence</th></tr>"]
        for p in report.problems:
            blocked = f"<br><span class=\"muted\">blocked by {_h(', '.join(p['failed_ancestors']))}</span>" if p.get("failed_ancestors") else ""
            parts.append(f"<tr><td>{_status(p['status'])}</td><td><code>{_h(p['id'])}</code></td>"
                         f"<td>{_h(p.get('message') or p.get('stage_error') or '')}{blocked}</td><td><code>{_h(_evidence(p))}</code></td></tr>")
        parts.append("</table>")
    if report.changed:
        parts += ["<h2>Changed since the run</h2><ul>", *(f"<li><code>{_h(c)}</code></li>" for c in report.changed), "</ul>"]
    if report.integrity_problems:
        parts += ["<h2>Integrity problems</h2><ul>", *(f"<li>{_h(p)}</li>" for p in report.integrity_problems), "</ul>"]
    if report.timing:
        parts += ["<h2>Timing</h2><table><tr><th>Corner</th><th>Setup slack (ns)</th><th>Hold slack (ns)</th><th>Violations</th><th>Fmax (MHz)</th></tr>"]
        parts += [f"<tr><td>{_h(t['corner'])}</td><td class=\"n\">{_fmt(t['setup_ns'])}</td><td class=\"n\">{_fmt(t['hold_ns'])}</td>"
                  f"<td class=\"n\">{'n/a' if t['violations'] is None else t['violations']}</td><td class=\"n\">{_fmt(t['fmax_mhz'], 1)}</td></tr>" for t in report.timing]
        parts.append("</table>")
    parts += ["<h2>Checks</h2><table><tr><th>Stage</th><th>Check</th><th>Status</th><th>Detail</th></tr>"]
    optional = ' <span class="muted">(not required)</span>'
    parts += [f"<tr><td>{_h(c['stage'])}</td><td><code>{_h(c['id'])}</code>{'' if c['required'] else optional}</td>"
              f"<td>{_status(c['status'])}</td><td>{_h(c.get('message') or '')}</td></tr>" for c in report.checks]
    parts.append("</table>")
    for title, items in (("Signoff blockers", report.result.get("signoff_blockers") or []),
                         ("Manual review items", report.project.get("manual_items") or [])):
        if items:
            parts += [f"<h2>{title}</h2><ul>", *(f"<li>{_h(i)}</li>" for i in items), "</ul>"]
    finals = [a for a in report.artifacts if a["final"]]
    if finals:
        parts += ["<h2>Artifacts</h2><table><tr><th>File</th><th>Size</th><th>SHA-256</th></tr>"]
        parts += [f"<tr><td><code>{_h(a['path'])}</code></td><td class=\"n\">{(a['bytes'] or 0) / 1024:.0f} KiB</td>"
                  f"<td><code>{_h(a['sha256'])}</code></td></tr>" for a in finals]
        parts.append("</table>")
    if report.tools:
        parts.append("<p class=\"muted\">Tools: " + _h("; ".join(f"{k} {v}" for k, v in report.tools.items())) + "</p>")
    parts.append(f"<p class=\"muted\">Written by chipauto report from <code>{_h(report.run)}</code>.</p></body></html>\n")
    return "".join(parts)


def render_json(report: Report) -> str:
    """Everything in the report, for agents and scripts."""
    data = {"verdict": report.verdict, "exit_code": report.exit_code, "run": str(report.run),
            "integrity": report.integrity, "integrity_problems": report.integrity_problems,
            "project": report.project, "problems": report.problems, "checks": report.checks,
            "timing": report.timing, "design": report.design, "tools": report.tools,
            "artifacts": report.artifacts, "result": report.result}
    if report.changed is not None:
        data["changed"] = report.changed
    return json.dumps(data, indent=2, default=str) + "\n"


RENDERERS = {"text": render_text, "markdown": render_markdown, "html": render_html, "json": render_json}

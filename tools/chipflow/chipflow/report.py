"""``chipflow report``: a readable summary of one run, for the terminal, Markdown or a single HTML file.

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
from pathlib import Path
import tomllib
from typing import Any

STATUS_ORDER = ("FAIL", "NOT RUN", "WARN", "MANUAL", "NOT APPLICABLE", "PASS")
VERDICTS = {0: "PASS", 1: "FAIL", 2: "INCOMPLETE"}
VERDICT_TEXT = {
    0: "every required check passed",
    1: "the design failed at least one required check",
    2: "at least one required check did not run or a tool failed",
}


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
    except tomllib.TOMLDecodeError as error:
        raise ReportError(f"{chip}: invalid TOML: {error}") from error
    root = chip.parent / str(raw.get("build", {}).get("root", "builds"))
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
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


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

    @property
    def exit_code(self) -> int:
        return int(self.result.get("exit_code", 2))

    @property
    def verdict(self) -> str:
        return "CANCELLED" if self.result.get("cancelled") else VERDICTS.get(self.exit_code, "INCOMPLETE")


def _timing(run: Path) -> list[dict]:
    rows = []
    for summary in sorted(run.glob("stages/**/summary.txt")):
        data: dict[str, Any] = {}
        for line in summary.read_text(encoding="utf-8", errors="replace").splitlines():
            parts = line.split()
            if len(parts) == 3 and parts[0] == "clock":
                data["clock"], data["period_ns"] = parts[1], float(parts[2])
            elif len(parts) == 2:
                try:
                    data[parts[0]] = float(parts[1])
                except ValueError:
                    pass
        if "setup_ws_s" not in data:
            continue
        setup_ns, hold_ns = data["setup_ws_s"] * 1e9, data.get("hold_ws_s", float("nan")) * 1e9
        period = data.get("period_ns")
        row = {"corner": summary.parent.name, "clock": data.get("clock"), "period_ns": period,
               "setup_ns": setup_ns, "hold_ns": hold_ns,
               "violations": int(sum(data.get(k, 0) for k in ("setup_vio", "hold_vio", "slew_vio", "cap_vio", "fanout_vio"))),
               "fmax_mhz": 1000.0 / (period - setup_ns) if period and period - setup_ns > 0 else None}
        rows.append(row)
    return rows


def _design(run: Path) -> dict:
    """Size figures where the flow recorded them (LibreLane's final metrics)."""
    metrics = _json(run / "stages/librelane/runs/chipflow/final/metrics.json")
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


def build_report(path: Path, verify: bool = False) -> Report:
    run = find_run(path)
    result = _json(run / "result.json")
    if not isinstance(result, dict) or "stages" not in result:
        raise ReportError(f"{run}/result.json is missing or not a chipflow result")
    project = _json(run / "resolved-project.json") or {}
    report = Report(run, result, project)
    required = set(result.get("required_checks", []))
    for stage in result.get("stages", []):
        for check in stage.get("checks", []):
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
    for name, info in (fingerprint.get("tools") or {}).items():
        if isinstance(info, dict) and info.get("version"):
            report.tools[name] = info["version"].split(" (")[0].split(" compiled")[0]
    if isinstance(fingerprint.get("librelane"), dict):
        report.tools["librelane"] = fingerprint["librelane"].get("version_output", "")
    seen = set()
    for stage in result.get("stages", []):
        for art in stage.get("artifacts", []):
            if art["path"] in seen:
                continue
            seen.add(art["path"])
            file = run / art["path"]
            report.artifacts.append({"path": art["path"], "sha256": art.get("sha256"),
                                     "bytes": file.stat().st_size if file.is_file() else None,
                                     "final": art["path"].startswith("artifacts/")})
    if verify:
        report.changed = []
        recorded = [(a["path"], a.get("sha256")) for s in result.get("stages", []) for a in s.get("artifacts", [])]
        recorded += [(e["path"], e.get("sha256")) for c in report.checks for e in c.get("evidence", [])]
        for rel, digest in dict(recorded).items():
            if digest and _sha256(run / rel) != digest:
                report.changed.append(rel)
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
    r = report.result
    rows = [("Target", f"{r.get('target', 'scl_c1d')} / {r.get('pdk', report.project.get('pdk', ''))}".rstrip(" /")),
            ("Top module", str(report.project.get("top", ""))),
            ("Run", report.run.name), ("Started", str(r.get("started", "")).replace("T", " ")[:19] + " UTC"),
            ("Duration", _duration(r)), ("chipflow", str(r.get("chipflow", ""))),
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
    if report.timing:
        out += ["", "Timing (ns):", f"  {'corner':<20} {'setup slack':>11} {'hold slack':>10} {'violations':>10} {'Fmax MHz':>9}"]
        out += [f"  {t['corner']:<20} {_fmt(t['setup_ns']):>11} {_fmt(t['hold_ns']):>10} {t['violations']:>10} {_fmt(t['fmax_mhz'], 1):>9}"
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
    if report.timing:
        parts += ["<h2>Timing</h2><table><tr><th>Corner</th><th>Setup slack (ns)</th><th>Hold slack (ns)</th><th>Violations</th><th>Fmax (MHz)</th></tr>"]
        parts += [f"<tr><td>{_h(t['corner'])}</td><td class=\"n\">{_fmt(t['setup_ns'])}</td><td class=\"n\">{_fmt(t['hold_ns'])}</td>"
                  f"<td class=\"n\">{t['violations']}</td><td class=\"n\">{_fmt(t['fmax_mhz'], 1)}</td></tr>" for t in report.timing]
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
    parts.append(f"<p class=\"muted\">Written by chipflow report from <code>{_h(report.run)}</code>.</p></body></html>\n")
    return "".join(parts)


def render_json(report: Report) -> str:
    """Everything in the report, for agents and scripts."""
    return json.dumps({"verdict": report.verdict, "exit_code": report.exit_code, "run": str(report.run),
                       "project": report.project, "problems": report.problems, "checks": report.checks,
                       "timing": report.timing, "design": report.design, "tools": report.tools,
                       "artifacts": report.artifacts, "result": report.result}, indent=2, default=str) + "\n"


RENDERERS = {"text": render_text, "markdown": render_markdown, "html": render_html, "json": render_json}

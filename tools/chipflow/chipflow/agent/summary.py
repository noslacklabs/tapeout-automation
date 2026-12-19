"""A compact, model-friendly summary of one run: what an agent (rule-based or not) needs to decide."""
from __future__ import annotations

from pathlib import Path
import re
from typing import Any

from chipflow.report import build_report

ERROR_CODE = re.compile(r"\[([A-Z]{2,5}-\d{4})\]\s*(.*)")


def flow_errors(run: Path, limit: int = 8) -> list[dict[str, str]]:
    """Tool error codes (OpenROAD style, such as PDN-0185) from the stage logs, first occurrence of each."""
    found: dict[str, str] = {}
    for log in sorted(run.glob("stages/*/*.stdout.log")) + sorted(run.glob("stages/*/*.stderr.log")):
        for line in log.read_text(encoding="utf-8", errors="replace").splitlines():
            if "ERROR" not in line:
                continue
            match = ERROR_CODE.search(line)
            if match and match.group(1) not in found:
                found[match.group(1)] = match.group(2).strip()[:200]
                if len(found) >= limit:
                    return [{"code": k, "message": v} for k, v in found.items()]
    return [{"code": k, "message": v} for k, v in found.items()]


def summarize(path: Path) -> dict[str, Any]:
    report = build_report(path)
    failed = [{"id": p["id"], "status": p["status"], "stage": p.get("stage"), "message": (p.get("message") or "")[:300]}
              for p in report.problems if p["status"] != "WARN"]
    return {
        "run": str(report.run),
        "exit_code": report.exit_code,
        "verdict": report.verdict,
        "failed": failed,
        "warnings": [p["id"] for p in report.problems if p["status"] == "WARN"],
        "timing": [{k: (round(v, 4) if isinstance(v, float) else v) for k, v in t.items()} for t in report.timing],
        "design": {k: (round(v, 3) if isinstance(v, float) else v) for k, v in report.design.items()},
        "flow_errors": flow_errors(report.run),
        "stage_errors": {s["id"]: s["error"] for s in report.result.get("stages", []) if s.get("error")},
    }

"""Command-line entry for the shared STA, for flows that run stages as commands.

``python -I -m chipauto.signoff.runner plan.json`` runs every corner of the plan
in the current directory. The exit code is 0 only if every corner's OpenSTA run
finished and wrote a complete summary; slack verdicts are made by the caller.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import json
from pathlib import Path
import sys

from .sta import SUMMARY_KEYS, StaCorner, complete_corners, read_summary, run_sta


def _chip_runs(plan, corners, env):
    from chipauto.targets.scl_c1d.stages.chip_timing import chip_sta_script, report_hashes
    from .wire_bounds import CASES

    jobs = [("", c) for c in corners]
    if plan["bounds"]:
        jobs.extend((case, replace(c, spef=Path(plan["bounds"][case]))) for case in CASES for c in corners)

    def run(job):
        case, corner = job
        root = Path.cwd() / case
        _, result, folder = run_sta(root, Path(plan["executable"]), env, plan["top"], Path(plan["netlist"]),
                                     Path(plan["sdc"]), (corner,), tuple(map(Path, plan["lefs"])),
                                     plan["timeout_s"], script=chip_sta_script)[0]
        row = {"corner": folder.relative_to(Path.cwd()).as_posix(), "returncode": result.returncode,
               "timed_out": result.timed_out, "reports": report_hashes(folder)}
        if result.error or result.cancelled:
            row["error"] = result.error or "cancelled"
        return row

    with ThreadPoolExecutor(max_workers=min(plan["threads"], len(jobs))) as workers:
        return list(workers.map(run, jobs))


def main(argv: list[str]) -> int:
    plan = json.loads(Path(argv[0]).read_text(encoding="utf-8"))
    corners = tuple(StaCorner(c["name"], c["kind"], tuple(Path(p) for p in c["liberty"]),
                              Path(c["spef"]) if c.get("spef") else None) for c in plan["corners"])
    if not complete_corners(corners):
        return 1
    env = {}  # run_command adds the inherited environment; nothing here to override
    if plan.get("chip_sta"):
        rows = _chip_runs(plan, corners, env)
        Path("sta-runs.json").write_text(json.dumps(rows, indent=2), encoding="utf-8")
        return 0 if all(r["returncode"] == 0 and not r["timed_out"] and not r.get("error")
                        and set(SUMMARY_KEYS) <= read_summary(Path(r["corner"])).keys() for r in rows) else 1
    runs = run_sta(Path.cwd(), Path(plan["executable"]), env, plan["top"], Path(plan["netlist"]), Path(plan["sdc"]),
                   corners, tuple(Path(p) for p in plan.get("lefs", [])), float(plan.get("timeout_s", 1800)))
    ok = all(result.succeeded and set(SUMMARY_KEYS) <= read_summary(folder).keys() for _, result, folder in runs)
    Path("sta-runs.json").write_text(json.dumps([{"corner": c.name, "returncode": r.returncode, "timed_out": r.timed_out}
                                                 for c, r, _ in runs], indent=2), encoding="utf-8")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))

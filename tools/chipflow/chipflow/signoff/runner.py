"""Command-line entry for the shared STA, for flows that run stages as commands.

``python -I -m chipflow.signoff.runner plan.json`` runs every corner of the plan
in the current directory. The exit code is 0 only if every corner's OpenSTA run
finished and wrote a complete summary; slack verdicts are made by the caller.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import sys

from .sta import SUMMARY_KEYS, StaCorner, read_summary, run_sta


def main(argv: list[str]) -> int:
    plan = json.loads(Path(argv[0]).read_text(encoding="utf-8"))
    corners = tuple(StaCorner(c["name"], c["kind"], tuple(Path(p) for p in c["liberty"]),
                              Path(c["spef"]) if c.get("spef") else None) for c in plan["corners"])
    env = {k: v for k, v in os.environ.items() if k in ("PATH", "HOME", "LANG", "LC_ALL", "TMPDIR", "LD_LIBRARY_PATH")}
    runs = run_sta(Path.cwd(), Path(plan["executable"]), env, plan["top"], Path(plan["netlist"]), Path(plan["sdc"]),
                   corners, tuple(Path(p) for p in plan.get("lefs", [])), float(plan.get("timeout_s", 1800)))
    ok = all(result.succeeded and all(k in read_summary(folder) for k in SUMMARY_KEYS) for _, result, folder in runs)
    Path("sta-runs.json").write_text(json.dumps([{"corner": c.name, "returncode": r.returncode, "timed_out": r.timed_out}
                                                 for c, r, _ in runs], indent=2), encoding="utf-8")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))

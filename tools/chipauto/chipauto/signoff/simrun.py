"""Command-line entry for the shared simulation, for flows that run stages as commands.

``python -I -m chipauto.signoff.simrun plan.json`` runs every case of the plan in the
current directory and writes ``sim-results.json``. Exit 0 means every case compiled,
ran and printed test lines; PASS and FAIL are judged by the caller.
"""
from __future__ import annotations

import json
from pathlib import Path
import sys

from .sim import run_case


def main(argv: list[str]) -> int:
    plan = json.loads(Path(argv[0]).read_text(encoding="utf-8"))
    results = []
    for case in plan["cases"]:
        out = run_case(Path.cwd(), case["label"], Path(plan["iverilog"]), Path(plan["vvp"]),
                       [Path(f) for f in case["files"]], list(case["tops"]), case.get("helper"),
                       float(plan.get("timeout_s", 600)), case.get("sdf_kind"),
                       include_dirs=[Path(d) for d in case.get("include_dirs", ())],
                       defines=list(case.get("defines", ())))
        out = {k: (str(v) if isinstance(v, Path) else v) for k, v in out.items()}
        out["expected"] = case["expected"]
        out["group"] = case["group"]
        out["sdf_kind"] = case.get("sdf_kind")  # the delay probe compares runs with and without SDF
        results.append(out)
    Path("sim-results.json").write_text(json.dumps(results, indent=2), encoding="utf-8")
    return 0 if all(not r.get("error") for r in results) else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))

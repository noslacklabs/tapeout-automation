"""Run the layout checks of a plan inside KLayout: ``klayout -b -zz -r layout_runner.py -rd plan=plan.json``.

KLayout is part of every open toolchain, so these checks need no Python package. The plan names the layouts
(``before`` and ``after`` the fill step), the PDK, the top cell and the ``report`` to write.
"""
from dataclasses import asdict
import json
from pathlib import Path
import sys

# This checkout's chipauto, not one that a toolchain has installed. Then KLayout finds its own modules first again.
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from chipauto.signoff import density, fill  # noqa: E402
sys.path.pop(0)


def run(plan: dict) -> dict:
    before, after = Path(plan["before"]), Path(plan["after"])
    result = {"error": None, "problems": [], "summary": "", "density": None}
    try:
        result["problems"], result["summary"] = fill.compare(before, after, plan["pdk"], plan["top"])
    except RuntimeError as error:
        result["error"] = str(error).splitlines()[0]
    result["density"] = asdict(density.check_layout(after, plan["pdk"], plan["top"]))
    return result


if "plan" in globals():
    _plan = json.loads(Path(globals()["plan"]).read_text(encoding="utf-8"))
    Path(_plan["report"]).write_text(json.dumps(run(_plan), indent=2) + "\n", encoding="utf-8")

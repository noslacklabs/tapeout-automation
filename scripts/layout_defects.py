#!/usr/bin/env python3
"""Plant layout defects in a finished LibreLane-target run and check that DRC and LVS catch them.

    python layout_defects.py RUN_DIR --toolchain FILE --out DIR      # with the Python ChipAuto is installed in

LibreLane reruns its own KLayout DRC, Magic DRC and Netgen steps with the run's settings on changed copies, and
ChipAuto's own checks judge the reports, as in a build:

* untouched layout and netlist: ``drc`` and ``lvs`` must PASS (the control)
* a 0.05 um wide strip of the lowest routing metal added to the GDS: ``drc`` must FAIL, in KLayout and in Magic
* two pins of one flip-flop swapped in the netlist extracted from the layout: ``lvs`` must FAIL

The run itself is never changed. Prints a JSON summary; exit 0 only if every case ends as listed.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys

from chipauto.runner.execution import sha256_file
from chipauto.signoff.evidence import Evidence
from chipauto.targets.librelane import checks
from chipauto.targets.librelane.pdks import PROCESSES
from chipauto.targets.librelane.toolchain import load_toolchain

METAL1 = {"ihp-sg13g2": (8, 0), "sky130A": (68, 20), "gf180mcuD": (34, 0)}   # GDS layer and datatype
STRIP = """
layout = RBA::Layout.new
layout.read($input)
top = layout.top_cell
layer = layout.layer($layer.to_i, $datatype.to_i)
top.shapes(layer).insert(RBA::DBox.new(1.0, 1.0, 1.05, 3.0))
layout.write($output)
"""


def rerun(step: Path, state: dict, out: Path, env: dict, python: Path) -> dict:
    """Run one LibreLane step again on ``state``; return its metrics."""
    out.parent.mkdir(parents=True, exist_ok=True)
    state_file = out.with_suffix(".state.json")
    state_file.write_text(json.dumps(state))
    done = subprocess.run([str(python), "-m", "librelane.steps", "run", "--config", str(step / "config.json"),
                           "--state-in", str(state_file), "--output", str(out)],
                          env=env, capture_output=True, text=True)
    if done.returncode or not (out / "state_out.json").is_file():
        raise SystemExit(f"{step.name} did not run ({done.returncode}): {(done.stdout + done.stderr)[-2000:]}")
    return json.loads((out / "state_out.json").read_text())["metrics"]


def swap_flop_pins(text: str) -> str:
    """Swap the first two different signal nets of the first flip-flop instance in an extracted netlist."""
    lines = re.sub(r"\n\+", " ", text).split("\n")
    for i, line in enumerate(lines):
        words = line.split()
        if len(words) > 4 and words[0][0] in "Xx" and re.search(r"_df|_sdf|_dff", words[-1]):
            signals = [k for k, w in enumerate(words[1:-1], 1)
                       if not re.fullmatch(r"(VPWR|VGND|VDD|VSS|VPB|VNB|VNW|VPW)", w)]
            first = signals[0]
            second = next(k for k in signals if words[k] != words[first])
            words[first], words[second] = words[second], words[first]
            lines[i] = " ".join(words)
            return "\n".join(lines)
    raise SystemExit("no flip-flop in the extracted netlist")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("run", type=Path)
    parser.add_argument("--toolchain", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    run, out = args.run.resolve(), args.out.resolve()
    if out.exists():
        parser.error(f"{out} exists; give a new directory")
    out.mkdir(parents=True)
    result = json.loads((run / "result.json").read_text())
    pdk, top = result["pdk"], json.loads((run / "resolved-project.json").read_text())["top"]
    toolchain = load_toolchain(args.toolchain).for_pdk(pdk)
    env, python = toolchain.env, toolchain.executable.parent / "python3"
    flow = run / "stages/librelane/runs/chipauto"
    steps = {name: checks._step(flow, name) for name in ("klayout-drc", "magic-drc", "netgen-lvs")}
    before = {name: json.loads((step / "state_in.json").read_text()) for name, step in steps.items()}

    layer, datatype = METAL1[pdk]
    (out / "strip.rb").write_text(STRIP)
    gds = out / "strip.gds"
    klayout = shutil.which("klayout", path=env["PATH"])
    subprocess.run([klayout, "-b", "-zz", "-r", str(out / "strip.rb"), "-rd", f"input={before['klayout-drc']['gds']}",
                    "-rd", f"layer={layer}", "-rd", f"datatype={datatype}", "-rd", f"output={gds}"], env=env, check=True)
    spice = out / "swapped.spice"
    spice.write_text(swap_flop_pins(Path(before["netgen-lvs"]["spice"]).read_text()))

    cases = {
        "control": ({}, {}, {"drc": "PASS", "lvs": "PASS"}),
        "metal strip too narrow": ({"gds": str(gds), "mag_gds": str(gds)}, {}, {"drc": "FAIL"}),
        "flip-flop pins swapped": ({}, {"spice": str(spice)}, {"lvs": "FAIL"}),
    }
    rows, ok = [], True
    for number, (label, (drc_change, lvs_change, want)) in enumerate(cases.items()):
        case = out / f"case{number}"
        metrics = json.loads((flow / "final/metrics.json").read_text())
        for name, step in steps.items():
            if ("lvs" if name == "netgen-lvs" else "drc") not in want:
                continue
            change = lvs_change if name == "netgen-lvs" else drc_change
            state = {**before[name], **{k: v for k, v in change.items() if k in before[name]}}
            if change and state == before[name]:
                raise SystemExit(f"{name}: the defect did not reach the step's inputs")
            new = rerun(step, state, case / step.name, env, python)
            metrics.update({k: v for k, v in new.items() if re.match(r"(klayout|magic)__drc|design__lvs", k)})
        metrics_file = case / "metrics.json"
        metrics_file.write_text(json.dumps(metrics))
        ev = Evidence(case, {"run": sha256_file(run / "result.json")})
        found = {}
        if "drc" in want:
            found["drc"] = checks.check_drc(ev, case, metrics, top, metrics_file, PROCESSES[pdk].drc_categories)
        if "lvs" in want:
            found["lvs"] = checks.check_lvs(ev, case, metrics, metrics_file)
        good = {k: c.status.value for k, c in found.items()} == want
        if label == "metal strip too narrow":  # each DRC tool has to see it by itself
            good &= metrics["klayout__drc_error__count"] > 0 and metrics["magic__drc_error__count"] > 0
        ok &= good
        rows.append({"case": label, "pdk": pdk, "expected": want, "as_expected": good,
                     "found": {k: f"{c.status.value}: {c.message}" for k, c in found.items()}})
    print(json.dumps(rows, indent=2))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())

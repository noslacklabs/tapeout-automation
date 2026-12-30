#!/usr/bin/env python3
"""Acceptance builds: each public project must reach its expected exit code, and each planted defect must
be caught by the check named for it. Used by CI; runs the same way locally.

    scripts/acceptance.py --out acceptance            # every open process (needs CHIPAUTO_TOOLCHAIN)
    scripts/acceptance.py --pdk sky130A ...           # one process
    scripts/acceptance.py --scl-toolchain FILE ...     # also the SCL projects (needs the confidential kit)

SCL builds are expected to exit 1 with parasitic_validation as their only failed check: the profile records
raw OpenRCX extraction as unvalidated (SCL-C1D-RCX-001), so no SCL build can reach 0 yet.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

REPO = Path(__file__).resolve().parents[1]


# Open process: suffix of its projects/counter-* and projects/pwm-*.
PROCESSES = {"ihp-sg13g2": "ihp", "sky130A": "sky130", "gf180mcuD": "gf180"}
# What the 0.8 ns clock breaks. On IHP it also leaves a hold violation; on the others hold is still met.
TOO_FAST = {"ihp": ["timing_hold", "timing_setup"], "sky130": ["timing_setup"], "gf180": ["timing_setup"]}


def planted_pwm_bug(work: Path, process: str = "ihp") -> Path:
    """The PWM with duty compared by <= instead of <: every duty cycle is one tick too long."""
    copy = work / f"pwm-bug-{process}"
    shutil.copytree(REPO / f"projects/pwm-{process}", copy, ignore=shutil.ignore_patterns("builds"))
    core = copy / "rtl/pwm_core.v"
    text = core.read_text()
    assert "(phase < duty)" in text
    core.write_text(text.replace("(phase < duty)", "(phase <= duty)"))
    return copy


def too_fast_counter(work: Path, process: str = "ihp") -> Path:
    """The counter at a 0.8 ns clock, which none of these processes can meet."""
    copy = work / f"counter-too-fast-{process}"
    shutil.copytree(REPO / f"projects/counter-{process}", copy, ignore=shutil.ignore_patterns("builds"))
    chip = copy / "chip.toml"
    text = chip.read_text()
    assert "period_ns = 20.0" in text
    chip.write_text(text.replace("period_ns = 20.0", "period_ns = 0.8"))
    return copy


def layout_defects(run: Path, out: Path, chipauto: str) -> list[tuple[str, str, bool]]:
    """scripts/layout_defects.py on a passing run, with the Python ChipAuto is installed in."""
    python = Path(shutil.which(chipauto)).parent / "python3"
    done = subprocess.run([str(python), str(REPO / "scripts/layout_defects.py"), str(run), "--toolchain",
                           os.environ["CHIPAUTO_TOOLCHAIN"], "--out", str(out)], stdout=subprocess.PIPE, text=True)
    try:
        cases = json.loads(done.stdout)
    except ValueError:
        return [("layout defects", f"did not run (exit {done.returncode})", False)]
    return [(c["case"], "; ".join(f"{k} {v}" for k, v in c["found"].items()), c["as_expected"]) for c in cases]


def failed_required(run: Path) -> list[str]:
    result = json.loads((run / "result.json").read_text())
    required = set(result.get("required_checks", []))
    return sorted(c["id"] for s in result["stages"] for c in s["checks"]
                  if c["id"] in required and c["status"] in ("FAIL", "NOT RUN"))


def newest_run(project: Path) -> Path | None:
    runs = sorted((project / "builds").glob("run-*"))
    return runs[-1] if runs else None


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--out", type=Path, default=Path("acceptance"), help="reports and a summary go here")
    parser.add_argument("--pdk", action="append", choices=list(PROCESSES), help="only this process (repeatable; default all)")
    parser.add_argument("--scl-toolchain", type=Path, help="SCL toolchain file; adds the SCL projects")
    parser.add_argument("--chipauto", default="chipauto", help="chipauto command (default: chipauto on PATH)")
    args = parser.parse_args()
    out = args.out.absolute()
    work = out / "work"
    if work.exists():
        shutil.rmtree(work)
    work.mkdir(parents=True)
    cf = args.chipauto.split()

    # (label, project directory, toolchain or None for CHIPAUTO_TOOLCHAIN, expected exit, checks that must fail)
    cases = []
    for process in (PROCESSES[p] for p in args.pdk or PROCESSES):
        cases += [
            (f"counter-{process}", REPO / f"projects/counter-{process}", None, 0, []),
            (f"pwm-{process}", REPO / f"projects/pwm-{process}", None, 0, []),
            (f"defect: {process} PWM duty off by one tick", planted_pwm_bug(work, process), None, 1, ["routed_tests", "rtl_tests"]),
            (f"defect: {process} counter at 0.8 ns", too_fast_counter(work, process), None, 1, TOO_FAST[process]),
        ]
    if args.scl_toolchain:
        for name in ("counter-scl", "pwm-scl"):
            cases.append((name, REPO / "projects" / name, args.scl_toolchain, 1, ["parasitic_validation"]))

    rows, ok, layout_rows = [], True, []
    for label, project, toolchain, want_exit, want_failed in cases:
        argv = [*cf, "build", str(project / "chip.toml")] + (["--toolchain", str(toolchain)] if toolchain else [])
        before = newest_run(project)
        code = subprocess.run(argv).returncode
        run = newest_run(project)
        run = run if run != before else None  # a build that stopped before creating a run
        failed = failed_required(run) if run else ["(no run)"]
        good = code == want_exit and failed == sorted(want_failed)
        ok &= good
        slug = label.split(":")[-1].strip().lower().replace(" ", "-").replace(".", "")
        if run:
            subprocess.run([*cf, "report", str(run), "--format", "html", "--out", str(out / f"{slug}.html")])
        if run and good and want_exit == 0 and label.startswith("counter-"):
            for case, found, caught in layout_defects(run, work / f"layout-{label}", cf[0]):
                ok &= caught
                layout_rows.append((label, case, found, "yes" if caught else "NO"))
        rows.append((label, want_exit, code, ", ".join(failed) or "none", "yes" if good else "NO"))

    lines = ["| Case | Expected exit | Exit | Failed required checks | As expected |", "|---|---:|---:|---|---|"]
    lines += [f"| {a} | {b} | {c} | {d} | {e} |" for a, b, c, d, e in rows]
    if layout_rows:
        lines += ["", "| Layout defect in | Case | ChipAuto's verdict | As expected |", "|---|---|---|---|"]
        lines += [f"| {a} | {b} | {c} | {d} |" for a, b, c, d in layout_rows]
    summary = "\n".join(lines) + "\n"
    (out / "summary.md").write_text(summary)
    print(summary)
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as handle:
            handle.write("## Acceptance builds\n\n" + summary)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())

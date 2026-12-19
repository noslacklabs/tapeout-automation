#!/usr/bin/env python3
"""Acceptance builds: each public project must reach its expected exit code, and each planted defect must
be caught by the check named for it. Used by CI; runs the same way locally.

    scripts/acceptance.py --out acceptance            # IHP projects and defects (needs CHIPFLOW_TOOLCHAIN)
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


def planted_pwm_bug(work: Path) -> Path:
    """pwm-ihp with duty compared by <= instead of <: every duty cycle is one tick too long."""
    copy = work / "pwm-bug"
    shutil.copytree(REPO / "projects/pwm-ihp", copy, ignore=shutil.ignore_patterns("builds"))
    core = copy / "rtl/pwm_core.v"
    text = core.read_text()
    assert "(phase < duty)" in text
    core.write_text(text.replace("(phase < duty)", "(phase <= duty)"))
    return copy


def too_fast_counter(work: Path) -> Path:
    """counter-ihp at a 0.8 ns clock, which IHP SG13G2 cannot meet."""
    copy = work / "counter-too-fast"
    shutil.copytree(REPO / "projects/counter-ihp", copy, ignore=shutil.ignore_patterns("builds"))
    chip = copy / "chip.toml"
    text = chip.read_text()
    assert "period_ns = 20.0" in text
    chip.write_text(text.replace("period_ns = 20.0", "period_ns = 0.8"))
    return copy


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
    parser.add_argument("--scl-toolchain", type=Path, help="SCL toolchain file; adds the SCL projects")
    parser.add_argument("--chipflow", default="chipflow", help="chipflow command (default: chipflow on PATH)")
    args = parser.parse_args()
    out = args.out.absolute()
    work = out / "work"
    if work.exists():
        shutil.rmtree(work)
    work.mkdir(parents=True)
    cf = args.chipflow.split()

    # (label, project directory, toolchain or None for CHIPFLOW_TOOLCHAIN, expected exit, checks that must fail)
    cases = [
        ("counter-ihp", REPO / "projects/counter-ihp", None, 0, []),
        ("pwm-ihp", REPO / "projects/pwm-ihp", None, 0, []),
        ("defect: PWM duty off by one tick", planted_pwm_bug(work), None, 1, ["routed_tests", "rtl_tests"]),
        ("defect: counter at 0.8 ns", too_fast_counter(work), None, 1, ["timing_hold", "timing_setup"]),
    ]
    if args.scl_toolchain:
        for name in ("counter-scl", "pwm-scl"):
            cases.append((name, REPO / "projects" / name, args.scl_toolchain, 1, ["parasitic_validation"]))

    rows, ok = [], True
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
        rows.append((label, want_exit, code, ", ".join(failed) or "none", "yes" if good else "NO"))

    lines = ["| Case | Expected exit | Exit | Failed required checks | As expected |", "|---|---:|---:|---|---|"]
    lines += [f"| {a} | {b} | {c} | {d} | {e} |" for a, b, c, d, e in rows]
    summary = "\n".join(lines) + "\n"
    (out / "summary.md").write_text(summary)
    print(summary)
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as handle:
            handle.write("## Acceptance builds\n\n" + summary)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())

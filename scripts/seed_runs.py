#!/usr/bin/env python3
"""Seed runs for the agent dataset: copies of the public projects with planted problems, each run through
`chipflow agent`, one run log per variant. Uses only public designs and the open IHP PDK.

    . ~/.local/share/chipflow/env.sh
    python3 scripts/seed_runs.py --out seed --jobs 2
    chipflow dataset export seed/logs/*.jsonl --out seed/dataset
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import shutil
import subprocess
import sys

REPO = Path(__file__).resolve().parents[1]


def sub(path: str, old: str, new: str):
    def change(project: Path) -> None:
        target = project / path
        text = target.read_text()
        if old not in text:
            raise SystemExit(f"{target}: {old!r} not found")
        target.write_text(text.replace(old, new, 1))
    return change


COUNTER_DIE = "die_um = [120.0, 120.0]"
PWM_DIE = "die_um = [100.0, 100.0]"
COUNTER_CLOCK = "period_ns = 20.0"

# name, base project, changes, agent flags, what is planted
VARIANTS = [
    ("pwm-die-40", "pwm-ihp", [sub("chip.toml", PWM_DIE, "die_um = [40.0, 40.0]")], ["--allow-floorplan"], "die too small"),
    ("pwm-die-45", "pwm-ihp", [sub("chip.toml", PWM_DIE, "die_um = [45.0, 45.0]")], ["--allow-floorplan"], "die too small"),
    ("pwm-die-55", "pwm-ihp", [sub("chip.toml", PWM_DIE, "die_um = [55.0, 55.0]")], ["--allow-floorplan"], "die too small"),
    ("counter-die-35", "counter-ihp", [sub("chip.toml", COUNTER_DIE, "die_um = [35.0, 35.0]")], ["--allow-floorplan"], "die too small"),
    ("counter-die-45-locked", "counter-ihp", [sub("chip.toml", COUNTER_DIE, "die_um = [45.0, 45.0]")], [], "die too small, growing not allowed"),
    ("counter-clock-0p8", "counter-ihp", [sub("chip.toml", COUNTER_CLOCK, "period_ns = 0.8")], [], "clock far too fast"),
    ("counter-clock-9p4", "counter-ihp", [sub("chip.toml", COUNTER_CLOCK, "period_ns = 9.4")], [], "clock slightly too fast"),
    ("counter-clock-9p8", "counter-ihp", [sub("chip.toml", COUNTER_CLOCK, "period_ns = 9.8")], [], "clock slightly too fast"),
    ("counter-clock-9p0", "counter-ihp", [sub("chip.toml", COUNTER_CLOCK, "period_ns = 9.0")], [], "setup misses by a few percent"),
    ("counter-clock-8p6", "counter-ihp", [sub("chip.toml", COUNTER_CLOCK, "period_ns = 8.6")], [], "setup misses by about 10%"),
    ("pwm-bug-compare", "pwm-ihp", [sub("rtl/pwm_core.v", "(phase < duty)", "(phase <= duty)")], [], "RTL bug: duty off by one tick"),
    ("pwm-bug-prescaler", "pwm-ihp", [sub("rtl/pwm_top.v", "prescaler #(.DIV(2))", "prescaler #(.DIV(3))")], [], "RTL bug: wrong prescaler"),
    ("counter-bug-enable", "counter-ihp", [sub("rtl/counter.v", "else if (en) count", "else count")], [], "RTL bug: ignores enable"),
    ("pwm-clean", "pwm-ihp", [], [], "nothing planted"),
]


def run(variant, out: Path, chipflow: list[str], max_attempts: int) -> tuple[str, int]:
    name, base, changes, flags, _ = variant
    project = out / "variants" / name
    if project.exists():
        shutil.rmtree(project)
    shutil.copytree(REPO / "projects" / base, project, ignore=shutil.ignore_patterns("builds"))
    for change in changes:
        change(project)
    log = out / "logs" / f"{name}.jsonl"
    log.unlink(missing_ok=True)
    argv = [*chipflow, "agent", str(project), "--out", str(out / "attempts"), "--log", str(log),
            "--max-attempts", str(max_attempts), *flags]
    with (out / "logs" / f"{name}.out").open("w") as handle:
        code = subprocess.run(argv, stdout=handle, stderr=subprocess.STDOUT).returncode
    return name, code


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--out", type=Path, default=Path("seed"))
    parser.add_argument("--jobs", type=int, default=2)
    parser.add_argument("--max-attempts", type=int, default=5)
    parser.add_argument("--only", nargs="*", help="variant names to run")
    parser.add_argument("--chipflow", default="chipflow")
    args = parser.parse_args()
    out = args.out.absolute()
    (out / "logs").mkdir(parents=True, exist_ok=True)
    chosen = [v for v in VARIANTS if not args.only or v[0] in args.only]
    with ThreadPoolExecutor(args.jobs) as pool:
        for name, code in pool.map(lambda v: run(v, out, args.chipflow.split(), args.max_attempts), chosen):
            print(f"{name}: agent exit {code}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())

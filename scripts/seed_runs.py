#!/usr/bin/env python3
"""Seed runs for the agent dataset: copies of the public projects with planted problems, each run through
`chipflow agent`, one run log per variant. Uses only public designs and the open IHP PDK.

    . ~/.local/share/chipflow/env.sh
    python3 scripts/seed_runs.py --out seed --jobs 2                      # seed-v1: counter and PWM
    python3 scripts/seed_runs.py --set designs --out seed --jobs 3 --prune  # seed-v2: eight more designs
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


# ---------------------------------------------------------------- set "designs" (seed-v2)
# Small public designs in scripts/seed-designs, each a spec.toml plus RTL and a self-checking testbench.
# Every variant is created through the guided flow (chipflow.guide.create_project) from a changed spec,
# then given a planted problem. Numbers come from baseline builds at 20 ns (cells, die area, slow-corner path).
DESIGNS = REPO / "scripts" / "seed-designs"
BASELINE = {  # die side at the default 40% utilization (um), slow-corner path at 20 ns with 4 ns I/O delays (ns)
    "alu8": (82.4, 7.2), "crc8": (68.8, 5.9), "fifo4": (115.0, 6.3), "lfsr16": (81.6, 6.0),
    "mac8": (138.0, 11.1), "mult8": (135.0, 5.6), "popcount16": (68.5, 7.2), "uart_tx": (83.4, 6.1),
}
BUGS = {
    "uart_tx": [("uart_tx.v", "if (tick == 2'd3)", "if (tick == 2'd2)"),
                ("uart_tx.v", "busy <= 1'b0; tx <= 1'b1;", "busy <= 1'b0; tx <= 1'b0;")],
    "lfsr16": [("lfsr16.v", "s[15] ^ s[13] ^ s[12] ^ s[10]", "s[15] ^ s[13] ^ s[11] ^ s[10]"),
               ("lfsr16.v", "s <= {seed, ~seed}", "s <= {seed, seed}")],
    "mult8": [("mult8.v", "p <= ra * rb;", "p <= ra * rb + 16'd1;"),
              ("mult8.v", "ra <= a; rb <= b;", "ra <= a; rb <= a;")],
    "alu8": [("alu8.v", "2'd1: r = a - b;", "2'd1: r = b - a;"),
             ("alu8.v", "zero <= (r == 8'd0);", "zero <= (r != 8'd0);")],
    "fifo4": [("fifo4.v", "wire do_pop  = pop && count != 3'd0;", "wire do_pop  = pop;"),
              ("fifo4.v", "assign full = count == 3'd4;", "assign full = count == 3'd3;")],
    "crc8": [("crc8.v", "8'h07", "8'h1D"), ("crc8.v", "else if (valid)", "else")],
    "popcount16": [("popcount16.v", "i < 16", "i < 15"),
                   ("popcount16.v", "if (!rst_n) count <= 5'd0;", "if (!rst_n) count <= 5'd1;")],
    "mac8": [("mac8.v", "acc + a * b;", "acc + a * b + 20'd1;"), ("mac8.v", "if (!rst_n || clear)", "if (!rst_n)")],
}


def design_variants() -> list[tuple]:
    """name, design, spec changes, chip.toml text changes, RTL change or None, agent flags, what is planted."""
    out = []
    for design, (side, path) in BASELINE.items():
        out.append((f"{design}-clean", design, {}, [], None, [], "nothing planted"))
        for f in (0.45, 0.6, 0.75):
            die = round(side * f, 1)
            out.append((f"{design}-die-{int(f * 100)}", design, {"floorplan": {"die_um": die}}, [], None,
                        ["--allow-floorplan"], "die too small"))
        out.append((f"{design}-die-55-locked", design, {"floorplan": {"die_um": round(side * 0.55, 1)}}, [], None, [],
                    "die too small, growing not allowed"))
        for f in (1.1, 0.95, 0.88, 0.8, 0.6):
            period = max(2.0, round(path * f, 2))
            # only the period changes; the I/O delays stay at the 4 ns written for 20 ns, as in seed-v1
            out.append((f"{design}-clock-{int(f * 100)}", design, {}, [("period_ns = 20.0", f"period_ns = {period}")], None,
                        [], f"clock at {f:.0%} of the baseline path"))
        out.append((f"{design}-hold", design, {}, [("uncertainty_ns = 0.25", "uncertainty_ns = 0.9"),
                                                   ("min_ns = 1.0", "min_ns = 0.0")], None, [],
                    "large clock uncertainty and zero input hold delay"))
        out.append((f"{design}-dense", design, {"floorplan": {"die_um": round(side * 0.8, 1)}},
                    [("target_density_pct = 50.0", "target_density_pct = 92.0")], None, ["--allow-floorplan"],
                    "high placement density"))
        for i, bug in enumerate(BUGS[design]):
            out.append((f"{design}-bug-{i}", design, {}, [], bug, [], f"RTL bug: {bug[1]!r} -> {bug[2]!r}"))
    # round-robin over designs, most informative kinds first, so a partial run still covers every design
    order = ["die-45", "clock-88", "bug-0", "die-60", "clock-95", "hold", "dense", "clock-80", "die-55-locked",
             "clock-60", "bug-1", "clean", "die-75", "clock-110"]
    return sorted(out, key=lambda v: (order.index(v[0][len(v[1]) + 1:]), v[1]))


def make_design_variant(variant, project: Path) -> None:
    sys.path.insert(0, str(REPO / "tools" / "chipflow"))
    from chipflow import guide
    name, design, spec_changes, chip_changes, bug, _, _ = variant
    folder = DESIGNS / design
    spec = guide.load_spec(folder / "spec.toml")
    spec = {**spec, **spec_changes}
    guide.create_project(spec, project)
    top = spec["top"]
    shutil.copyfile(folder / f"{top}.v", project / "rtl" / f"{top}.v")
    shutil.copyfile(folder / f"{top}_tb.v", project / "tb" / f"{top}_tb.v")
    chip = project / "chip.toml"
    for old, new in chip_changes:
        if old not in chip.read_text():
            raise SystemExit(f"{chip}: {old!r} not found")
        chip.write_text(chip.read_text().replace(old, new))
    if bug:
        sub(f"rtl/{top}.v", bug[1], bug[2])(project)
    (project / guide.DRAFT).unlink()


def run(variant, out: Path, chipflow: list[str], max_attempts: int, prune: bool = False) -> tuple[str, int]:
    name = variant[0]
    project = out / "variants" / name
    if project.exists():
        shutil.rmtree(project)
    if len(variant) == 7:
        make_design_variant(variant, project)
        flags = variant[5]
    else:
        _, base, changes, flags, _ = variant
        shutil.copytree(REPO / "projects" / base, project, ignore=shutil.ignore_patterns("builds"))
        for change in changes:
            change(project)
    log = out / "logs" / f"{name}.jsonl"
    log.unlink(missing_ok=True)
    argv = [*chipflow, "agent", str(project), "--out", str(out / "attempts"), "--log", str(log),
            "--max-attempts", str(max_attempts), *flags]
    with (out / "logs" / f"{name}.out").open("w") as handle:
        code = subprocess.run(argv, stdout=handle, stderr=subprocess.STDOUT).returncode
    if prune:  # the log holds every summary; the attempt copies and their builds are large
        for folder in (out / "attempts").glob(f"{name}-*"):
            shutil.rmtree(folder, ignore_errors=True)
        shutil.rmtree(project / "builds", ignore_errors=True)
    return name, code


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--out", type=Path, default=Path("seed"))
    parser.add_argument("--jobs", type=int, default=2)
    parser.add_argument("--max-attempts", type=int, default=5)
    parser.add_argument("--only", nargs="*", help="variant names to run")
    parser.add_argument("--chipflow", default="chipflow")
    parser.add_argument("--set", choices=["projects", "designs", "all"], default="projects",
                        help="projects: planted problems in counter-ihp and pwm-ihp (seed-v1); designs: the "
                             "scripts/seed-designs set (seed-v2)")
    parser.add_argument("--skip-done", action="store_true", help="skip variants whose log already has an end record")
    parser.add_argument("--prune", action="store_true", help="delete attempt copies after each variant (keeps logs)")
    parser.add_argument("--list", action="store_true", help="print the variants and exit")
    args = parser.parse_args()
    out = args.out.absolute()
    (out / "logs").mkdir(parents=True, exist_ok=True)
    pool_of = {"projects": VARIANTS, "designs": design_variants(), "all": VARIANTS + design_variants()}[args.set]
    chosen = [v for v in pool_of if not args.only or v[0] in args.only]
    if args.skip_done:
        chosen = [v for v in chosen if '"kind": "end"' not in ((out / "logs" / f"{v[0]}.jsonl").read_text()
                                                              if (out / "logs" / f"{v[0]}.jsonl").is_file() else "")]
    if args.list:
        for v in chosen:
            print(f"{v[0]}: {v[-1]}")
        return 0
    with ThreadPoolExecutor(args.jobs) as pool:
        for name, code in pool.map(lambda v: run(v, out, args.chipflow.split(), args.max_attempts, args.prune), chosen):
            print(f"{name}: agent exit {code}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())

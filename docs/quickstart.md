# Quickstart

From a clean Linux machine to your own design's layout and report in about ten minutes. Everything here uses the
open toolchain (LibreLane on IHP SG13G2); the SCL target needs its confidential kit, see [SCL target](scl-target.md).

## 1. Install (about 2 minutes)

With Nix (flakes enabled):

```bash
git clone https://github.com/noslacklabs/tapeout-automation && cd tapeout-automation
scripts/setup-open-toolchain.sh ~/.local/share/chipflow
. ~/.local/share/chipflow/env.sh
chipflow --version
```

Or with Docker, from the repository root (the image is 7.9 GB):

```bash
docker build -f docker/Dockerfile -t chipflow-open .
docker run --rm -it -v "$PWD:/work" chipflow-open bash
```

Both pin every tool, the Python packages and the PDK commit, and set `CHIPFLOW_TOOLCHAIN`, so `--toolchain` is
optional from here on. Details: [installing](install.md).

## 2. Build the reference counter (about 80 seconds)

```bash
chipflow build projects/counter-ihp/chip.toml
chipflow report projects/counter-ihp
```

Expect `Exit 0` and a report that opens with `counter-ihp: PASS (exit 0)` and 24 required checks passing. The run
is under `projects/counter-ihp/builds/run-*/`: `result.json`, every stage's evidence, and `artifacts/` with the GDS,
DEF, netlists, SPEF and SDFs.

## 3. Start your own project

```bash
chipflow init my-chip --target librelane --rtl path/to/top.v --top top
```

Yosys reads the top module's ports. The clock and reset are found by name (`clk`, `rst_n`, ...); pass `--clock`,
`--reset` and `--reset-active` if the names differ. To start from a working example instead, leave out `--rtl`.

Then open `my-chip/chip.toml` and review what `init` could only guess. Each guess is listed under
`verification.manual_items`, and the report repeats them until you remove them:

| Field | What to set |
|---|---|
| `clock.period_ns` | your target clock period (default 20 ns) |
| `reset.kind`, `reset.active` | as the RTL actually behaves |
| `io.inputs`, `io.outputs` | real input/output delays and output loads (the defaults are 5% to 20% of the period and 6 fF) |
| `floorplan` | `core_utilization_pct = 40.0` lets LibreLane size the die; use `die_um = [w, h]` for a fixed size |
| `tb/<top>_tb.v` | the starter testbench only checks that outputs leave X after reset; add real checks, each printing one `PASS:` or `FAIL:` line, and set `expected_passes` |

## 4. Build and read the result

```bash
chipflow build my-chip/chip.toml
chipflow report my-chip
chipflow report my-chip --format html --out my-chip/report.html
```

| Exit | What to do |
|---|---|
| 0 | every required check passed |
| 1 | the report's "Needs attention" list names the failed checks and the evidence file to open first (for example `timing_setup` with the slack per corner) |
| 2 | something did not run; the same list says which check and why (a missing tool, a crashed step, a testbench that printed the wrong number of lines) |

For CI, `chipflow report my-chip --exit-code` exits with the run's own code, and `--verify` rechecks every
artifact hash.

## Next

- [New projects and reports](new-project.md): everything `init` and `report` do.
- [LibreLane target](librelane-target.md) and [signoff checks](signoff-checks.md): what each check means.
- [Adding a target](adding-a-target.md): bring another PDK or flow.

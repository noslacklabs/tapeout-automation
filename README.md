# Tapeout Automation

`chipflow` turns a digital chip project (RTL, `chip.toml`, constraints and tests) into a layout and a verdict you can
trust. Every build runs the physical flow and then checks the result itself: DRC, LVS, parasitics, static timing over
three corners, SDF, and simulation on the RTL and on the routed netlist with delays. Each check needs evidence files
and input hashes before it can PASS, and the exit code says what happened:

| Exit | Meaning |
|---|---|
| 0 | every required check passed |
| 1 | the design failed a check (for example negative slack or an LVS mismatch) |
| 2 | a check could not run or a tool failed; never reported as a pass |

`signoff_ready` stays false: chipflow is a development flow and lists what still stands between a build and a
tapeout in every result. See the [result contract](docs/result-contract.md).

## Targets

A project picks its target with `technology.id` in `chip.toml`.

| Target | PDK and flow | Reference project | Status |
|---|---|---|---|
| `librelane` | [LibreLane](https://github.com/librelane/librelane) 3.0.19 on IHP SG13G2 (sky130 and gf180 accepted, not qualified) | [counter-ihp](projects/counter-ihp), [pwm-ihp](projects/pwm-ihp) | Both build with exit 0 and 24 required checks, locally, in Docker and in CI; planted defects exit 1 |
| `scl_c1d` | chipflow's own Yosys/OpenROAD/KLayout stages on the confidential SCL C1D 1.2 µm kit, 2×2 mm frame | [S8](projects/s8), [counter-scl](projects/counter-scl), [pwm-scl](projects/pwm-scl) | Physical flow, DRC, LVS and presubmission run on S8; the newer timing and simulation stages have not run on the kit yet. counter-scl and pwm-scl pass their pad and RTL checks here. See [SCL target](docs/scl-target.md) |

## Quickstart

```bash
# 1. Install the pinned open toolchain (or use Docker, see docs/install.md)
scripts/setup-open-toolchain.sh ~/.local/share/chipflow
. ~/.local/share/chipflow/env.sh

# 2. Build the reference counter and read the result
chipflow build projects/counter-ihp/chip.toml
chipflow report projects/counter-ihp

# 3. Start your own project from your RTL
chipflow init my-chip --target librelane --rtl path/to/top.v --top top
chipflow build my-chip/chip.toml
chipflow report my-chip --format html --out my-chip/report.html
```

The [quickstart](docs/quickstart.md) walks through this in about ten minutes, including what to edit after `init`.

Any AI agent can design a chip with it: describe the chip, answer a few questions and get a project to build, through the MCP server or the CLI's JSON output ([AI agents](docs/ai-agents.md), [AGENTS.md](AGENTS.md)). `chipflow agent` retries a failing build with small implementation changes, and `chipflow mcp` lets an AI client build, read results and edit attempt copies; neither may change the clock, I/O or tests ([agents](docs/agent.md)). `chipflow dataset export` turns their run logs into LoRA training data and `chipflow dataset score` measures a model against it ([fine-tuning data](docs/dataset.md)).

## What a build checks (LibreLane target)

| Group | Required checks |
|---|---|
| Inputs | `toolchain` (every tool and the PDK commit fingerprinted), `configuration` |
| Physical | `lint`, `mapped_netlist`, `routing`, `layout_xor`, `drc`, `lvs`, `antenna`, `power_connectivity`, `flow_constraints` |
| Parasitics | `parasitic_artifact`, `parasitic_units`, `parasitic_coverage` |
| Timing (chipflow's own OpenSTA run) | `timing_coverage`, `timing_setup`, `timing_hold`, `timing_limits`, `sdf_min`, `sdf_typ`, `sdf_max` |
| Simulation (Icarus) | `rtl_tests`, `routed_tests` (no delays and each SDF corner), `sdf_annotation_probe` |

Details: [LibreLane target](docs/librelane-target.md), [signoff checks](docs/signoff-checks.md).

## Repository layout

| Path | What it holds |
|---|---|
| `tools/chipflow/chipflow/` | the engine: CLI, runner and result contract (`runner/`), shared signoff (`signoff/`), targets (`targets/<id>/`), `init` (`scaffold.py`), `report` (`report.py`), installers (`install.py`) |
| `projects/` | `counter-ihp`, `pwm-ihp`, `uart-fifo`, `spi-regs` (LibreLane); `counter-scl`, `pwm-scl`, `s8` (SCL); see [acceptance projects](docs/acceptance.md) |
| `nix/`, `scripts/setup-open-toolchain.sh`, `docker/` | the pinned open toolchain: Nix flake, hash-locked LibreLane requirements, setup script, Dockerfile |
| `toolchains/` | example toolchain files; your `toolchains/local*.toml` stays out of git |
| `reference/`, `docs/milestone-*.md` | evidence and history of the SCL milestones |

## Documentation

Start with the [docs index](docs/README.md). Most used: [quickstart](docs/quickstart.md),
[installing](docs/install.md), [new projects and reports](docs/new-project.md),
[adding a target](docs/adding-a-target.md), [CI](docs/ci.md). Release notes: [changelog](CHANGELOG.md).

## Tests

```bash
cd tools/chipflow && python -m unittest discover -s tests
```

280 tests run without any EDA tool; tests that need Icarus or Yosys run when `CHIPFLOW_TEST_IVERILOG_BIN` and
`CHIPFLOW_TEST_YOSYS` are set, and tests that need the SCL kit skip themselves. CI runs all of this on every push,
plus the [acceptance builds](docs/acceptance.md) ([CI](docs/ci.md)).

This repository is public. The confidential SCL kit, local toolchain files and build runs stay outside version
control.

## Licence

Apache-2.0 ([LICENSE](LICENSE), [NOTICE](NOTICE)), copyright 2026 NoSlack Labs. This covers the code, the docs and
the datasets in `datasets/`. It does not cover the SCL kit or any other foundry material, which is never in this repository.

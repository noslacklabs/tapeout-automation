# ChipAuto

ChipAuto turns a digital chip project (RTL, `chip.toml`, constraints and tests) into a layout and a verdict you can
trust. Every build runs the physical flow and then checks the result itself: DRC, LVS, parasitics, static timing at
every corner of the process, SDF, and simulation on the RTL and on the routed netlist with delays. Each check needs evidence files
and input hashes before it can PASS, and the exit code says what happened:

| Exit | Meaning |
|---|---|
| 0 | every required check passed |
| 1 | the design failed a check (for example negative slack or an LVS mismatch) |
| 2 | a check could not run or a tool failed; never reported as a pass |

`signoff_ready` stays false: ChipAuto is a development flow and lists what still stands between a build and a
tapeout in every result. See the [result contract](docs/result-contract.md).

## Processes

| Process | `technology.pdk` | Reference projects | Signoff corners |
|---|---|---|---|
| IHP SG13G2, 130 nm | `ihp-sg13g2` | [counter-ihp](projects/counter-ihp), [pwm-ihp](projects/pwm-ihp) | 3 |
| SkyWater SKY130, 130 nm | `sky130A` | [counter-sky130](projects/counter-sky130), [pwm-sky130](projects/pwm-sky130) | 9 |
| GlobalFoundries GF180MCU, 180 nm | `gf180mcuD` | [counter-gf180](projects/counter-gf180), [pwm-gf180](projects/pwm-gf180) | 9 |

All six projects pass all 24 required checks, and planted defects in the logic, the clock, the layout and the netlist
fail the check named for them ([acceptance](docs/acceptance.md)). The flow is
[LibreLane](https://github.com/librelane/librelane) 3.0.19 with pinned tools and PDKs; ChipAuto writes its configuration
and judges the result itself.

## Quickstart

```bash
# A shell with the tools, LibreLane and the PDK, on the current folder
docker run --rm -it --user "$(id -u):$(id -g)" -v "$PWD:/work" ghcr.io/noslacklabs/chipauto:ihp-sg13g2 bash

# A first chip: a small counter with its testbench
chipauto init first-chip --target librelane
chipauto build first-chip/chip.toml
chipauto report first-chip

# Your own RTL
chipauto init my-chip --target librelane --rtl top.v --top top
chipauto build my-chip/chip.toml
```

The images are not published yet; the [quickstart](docs/quickstart.md) shows how to build one, and what to edit after
`init`. To install on Linux without a container, see [installing](docs/install.md#linux-with-nix).

Any AI agent can design a chip with it: describe the chip, answer a few questions and get a project to build, through the MCP server or the CLI's JSON output ([AI agents](docs/ai-agents.md), [AGENTS.md](AGENTS.md)). `chipauto agent` retries a failing build with small implementation changes, and `chipauto mcp` lets an AI client build, read results and edit attempt copies; neither may change the clock, I/O or tests ([agents](docs/agent.md)). `chipauto dataset export` turns their run logs into LoRA training data and `chipauto dataset score` measures a model against it ([fine-tuning data](docs/dataset.md)).

## What a build checks

| Group | Required checks |
|---|---|
| Inputs | `toolchain` (every tool and the PDK fingerprinted), `configuration` |
| Physical | `lint`, `mapped_netlist`, `routing`, `layout_xor`, `drc`, `lvs`, `antenna`, `power_connectivity`, `flow_constraints` |
| Parasitics | `parasitic_artifact`, `parasitic_units`, `parasitic_coverage` |
| Timing (ChipAuto's own OpenSTA run) | `timing_coverage`, `timing_setup`, `timing_hold`, `timing_limits`, `sdf_min`, `sdf_typ`, `sdf_max` |
| Simulation (Icarus) | `rtl_tests`, `routed_tests` (no delays and each SDF corner), `sdf_annotation_probe` |

Details: [LibreLane target](docs/librelane-target.md), [signoff checks](docs/signoff-checks.md).

## Repository layout

| Path | What it holds |
|---|---|
| `tools/chipauto/chipauto/` | the engine: CLI, runner and result contract (`runner/`), shared signoff (`signoff/`), targets (`targets/<id>/`), `init` (`scaffold.py`), `report` (`report.py`), installers (`install.py`) |
| `projects/` | the reference projects, a counter and a PWM per process, and two larger examples, `uart-fifo` and `spi-regs`; see [acceptance projects](docs/acceptance.md) |
| `nix/`, `scripts/setup-open-toolchain.sh`, `docker/` | the pinned open toolchain: Nix flake, hash-locked LibreLane requirements, setup script, container image |
| `toolchains/` | example toolchain files; your `toolchains/local*.toml` stays out of git |

## Documentation

Start with the [docs index](docs/README.md). Most used: [quickstart](docs/quickstart.md),
[installing](docs/install.md), [new projects and reports](docs/new-project.md),
[adding a target](docs/adding-a-target.md), [CI](docs/ci.md). Release notes: [changelog](CHANGELOG.md).

## Tests

```bash
cd tools/chipauto && python -m unittest discover -s tests
```

Most tests run without any EDA tool; those that need Icarus or Yosys run when `CHIPAUTO_TEST_IVERILOG_BIN` and
`CHIPAUTO_TEST_YOSYS` are set. CI runs all of this on every push, plus the [acceptance builds](docs/acceptance.md)
([CI](docs/ci.md)).

ChipAuto also has an optional target for a confidential kit, with its own projects and records in this repository. Only
people who have that kit need it: [SCL target](docs/scl-target.md).

## Licence

Apache-2.0 ([LICENSE](LICENSE), [NOTICE](NOTICE)), copyright 2026 NoSlack Labs. This covers the code, the docs and
the datasets in `datasets/`. It does not cover foundry material, which is never in this repository.

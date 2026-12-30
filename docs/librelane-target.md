# LibreLane target

`technology.id = "librelane"` builds a project with [LibreLane](https://github.com/librelane/librelane) 3.0.19
on an open PDK and judges the result with ChipAuto's own checks.

| `technology.pdk` | Cell library | PDK version (the one LibreLane 3.0.19 pins) | Signoff corners | Full KLayout DRC deck |
|---|---|---|---|---|
| `ihp-sg13g2` | `sg13g2_stdcell` | IHP-Open-PDK `c4b8b4e5` | 3 | 173 rules |
| `sky130A` | `sky130_fd_sc_hd` | open_pdks `8afc8346` | 9 | 256 rules |
| `gf180mcuD` | `gf180mcu_fd_sc_mcu7t5v0` | open_pdks `54435919` | 9 | 651 rules |

All three are qualified to one standard: a counter and a PWM pass every required check, and planted defects in the
logic, the clock, the layout and the netlist fail ([acceptance projects](acceptance.md)). Other cell libraries of these
PDKs are refused. The output is a macro (GDS, DEF, LEF, netlists, SPICE, SDC, SPEF) for integration, for example as a Tiny Tapeout
tile; there is no pad frame.

## How it works

1. **Project.** `chip.toml` states sources, clock, reset, I/O delays and loads, floorplan size and RTL tests
   ([counter example](../projects/counter-ihp/chip.toml)). Buses are declared once with `width`.
2. **Configuration.** ChipAuto writes one SDC from the project and points both `PNR_SDC_FILE` and
   `SIGNOFF_SDC_FILE` at it, so a constraint change reaches P&R and signoff STA. It sets every LibreLane
   checker to report without stopping the flow.
3. **Toolchain gate.** The toolchain file ([example](../toolchains/librelane-ihp.example.toml)) gives the LibreLane
   executable and version, each PDK's place and version, and the whole search path. `chipauto doctor` fingerprints
   LibreLane, Yosys, OpenROAD, Magic, Netgen, KLayout, Verilator, Ruby and OpenSTA and rejects a changed PDK.
4. **RTL tests.** Each testbench runs in Icarus and prints one `PASS:` or `FAIL:` line per case; the count must equal
   `expected_passes`.
5. **Flow and checks.** LibreLane runs in `stages/librelane`. ChipAuto then reads its reports:

| Check | PASS needs | NOT RUN (exit 2) when |
|---|---|---|
| `lint`, `mapped_netlist` | zero lint, synthesis-check, unmapped-cell and latch counts | metric missing |
| `routing`, `layout_xor`, `antenna`, `power_connectivity` | zero router DRC, Magic/KLayout XOR, antenna and PDN counts | metric missing |
| `drc` | KLayout database for the right top cell that declares at least the full deck's rules and has 0 markers, matching the metric; Magic 0 | database missing, empty, invalid, fewer rules than the full deck, count mismatch |
| `lvs` | exactly one Netgen final result, `Circuits match uniquely.`, all LVS counts 0 | report missing or ambiguous |
| `flow_constraints` | final SDC has the project clock and every declared I/O delay; every top port bit is constrained and every declared port exists; both SDC variables are ChipAuto's file; LibreLane's `check_setup` clean; no floating nets | LibreLane's SDC, port header or STA reports missing |
| `parasitic_*`, `timing_*`, `sdf_*` | ChipAuto's own SPEF checks and OpenSTA run, shared with every target; see [shared signoff checks](signoff-checks.md) | see there |
| `timing_crosscheck` (not required) | ChipAuto's worst slacks equal LibreLane's within 10 ps per corner; otherwise WARN | |
| `parasitic_validation` | always MANUAL: OpenRCX rules are not independently correlated | |

`signoff_ready` stays false: extraction correlation, Icarus's missing timing checks and a submission bundle are
listed as signoff blockers.

## Layer fill

```toml
[floorplan]
die_um = [210.0, 210.0]
target_density_pct = 55.0
fill = true
```

Foundries need every layer to cover a certain share of the die. `fill = true` adds unconnected fill shapes to the
finished layout to get there. It is off by default. The step runs after `layout_xor` and before DRC and LVS, so DRC,
LVS and `artifacts/chip.gds` are about the filled layout. LVS then extracts from the GDS instead of the DEF.

On IHP SG13G2 the PDK's own fill macros run first. They only work inside a seal ring, so a layout without one gets a
temporary frame. A metal layer that is still outside a limit gets ChipAuto's fill in place of the PDK's: rectangles
within the PDK's fill rules, as far apart as the limits allow.

LibreLane's settings name no fill script for sky130A and gf180mcuD, but both PDKs carry one. ChipAuto runs it
(`generate_fill.py` in Magic, `fill_all.rb` in KLayout), then refills metal layers that miss a limit where its own fill
covers more. On gf180mcuD the build also turns on the fill rules of the foundry's DRC deck.

| Check | PASS needs | NOT RUN (exit 2) when |
|---|---|---|
| `fill` (required when `fill = true`) | fill was added, every other layer and label is unchanged, and the new shapes keep the width, spacing and distance rules of the process | the step produced no layout, or no fill |
| `density` (not required) | every [density limit](signoff-checks.md#layer-density-30-dec-2026) met; otherwise WARN | layout unreadable |

- **Timing leaves fill out.** Extraction reads the routed DEF, which has no fill, so the capacitance it adds is in no
  report. Every filled build lists this as a signoff blocker.
- **Fill the die, not a block inside it.** The LEF does not show fill, so wires that a larger chip routes over a filled
  block could short to it. For a block, leave `fill` off and fill the finished chip.
- **gf180mcuD stays under some density limits.** The design manual (13.3) allows only 2 µm squares, 1.2 µm apart, 2 µm
  from wires on the same layer and 1 µm from wires on the layers above and below. Between routed wires that leaves too
  little room for 30% on Metal2 to Metal4, so `density` is WARN. ChipAuto keeps the fill rules and does not use the
  PDK script's option to ignore the neighbouring layers: that option breaks rules DM.4 to DM.7, and Metal2 and Metal3
  stay under 30% even with it.
- **sky130A's fill rules come from the PDK's fill generator.** The PDK has no deck for them. Its Magic DRC reports
  fill that touches a wire, but not fill that is too close to other fill; the `fill` check does.
- Rules DM.9 and DM.10 (staggered squares, not coded in the foundry's deck either) are not checked.

### Results (30 Dec 2026)

`fill = true` in copies of the two larger examples, WSL Ubuntu. All six builds exit 0 with 25 of 25 required checks,
DRC and LVS on the filled layout included. Setup and hold slacks equal those without fill, because timing leaves it out.

| Project | Process | Fill shapes | Density limits met | Without fill |
|---|---|---:|---:|---:|
| `uart-fifo` | IHP SG13G2 | 8,854 | 16 of 16 | 4 of 16 |
| `spi-regs` | IHP SG13G2 | 5,996 | 16 of 16 | 4 of 16 |
| `uart-fifo` | sky130A | 27,524 | 14 of 14 | 2 of 14 |
| `spi-regs` | sky130A | 25,990 | 14 of 14 | 2 of 14 |
| `uart-fifo` | gf180mcuD | 10,816 | 3 of 6 | 2 of 6 |
| `spi-regs` | gf180mcuD | 6,574 | 3 of 6 | 1 of 6 |

Still under 30% on gf180mcuD (`uart-fifo`, `spi-regs`): Metal2 11.8% and 11.5%, Metal3 13.1% and 15.8%, Metal4 15.1%
and 15.6%.

Planted in the filled layout of each of the six builds, `fill` fails on all of them: fill on a wire, fill too close to
other fill, and a deleted wire. On gf180mcuD the foundry's deck reports the first two as well (tried on `spi-regs`).

### More on IHP

From the first version of this step, on cloud Linux:

| | uart-fifo | spi-regs |
|---|---|---|
| Metal2 and Metal3 with only the PDK's fill (35% needed) | 14.0%, 12.5% | 16.8%, 16.1% |
| Metal2 and Metal3 in the build | 40.7%, 41.0% | 37.8%, 43.7% |

IHP's own density deck also reports no violation on either. As a test of the missing capacitance, STA was repeated
with every wire capacitance raised by the same factor. Both designs pass all corners at 1.5 times. At 2 times
`spi-regs` misses hold in the slow corner by under 1 ps. This was not repeated on sky130A or gf180mcuD.

A 2 × 1.8 mm test layout (35 copies of the UART, never through the full flow) also meets all 16 limits, in every
800 µm window. Filling it took about 5 minutes, most of it in the PDK's active and poly macro, and the check 2.5.
No layout this large has been filled on sky130A or gf180mcuD.

## What differs per process

- **gf180mcuD, KLayout DRC.** The PDK's LibreLane configuration names no KLayout deck, so LibreLane alone would skip that check,
  and the deck's rule groups are off unless asked for. ChipAuto passes the deck with the switches of the PDK's own
  `run_drc.py` for option D (5 metals, 11 kÅ top metal, MIM option B, front end, back end, off-grid and connectivity rules on).
- **Corners.** sky130A and gf180mcuD are timed at three library corners with three extraction corners each
  ([corners per process](signoff-checks.md#corners-per-process)). IHP's PDK has one extraction corner.
- **Simulation models.** What ChipAuto adapts for Icarus is listed under [simulation](signoff-checks.md#simulation-19-dec-2026).

## Results

See [acceptance projects](acceptance.md#results-29-december-2026) for every build and defect. Unit tests cover the same rules
with a scripted LibreLane stand-in, including truncated SPEF, empty or partial DRC databases, count mismatches, LVS
mismatches, missing artifacts and PDK drift.

## Setting up the environment

Use a container image or the setup script in [installing the open toolchain](install.md). Both pin every tool, the
Python packages and the PDK, and write the toolchain file for you. A hand-written toolchain file
(`toolchains/librelane-ihp.example.toml`) still works and is checked the same way by `chipauto doctor`.

## Limits

- One clock, no bidirectional ports, no macros, no pad ring.
- **Density is not checked.** The `drc` check does not include metal density or fill rules on any process: they apply to a
  whole chip, and a small macro cannot meet them alone. sky130's PDK default also leaves the floating-metal rules off. Run the
  foundry's or shuttle's precheck on the assembled chip.
- A design LibreLane cannot finish (for example, unroutable) ends as an infrastructure failure (exit 2), because
  LibreLane stops without complete reports.
- Project overrides are limited to tuning prefixes (`SYNTH_`, `FP_`, `PL_`, `GRT_`, `DRT_`, `CTS_`, `RSZ_`, `PDN_`,
  `DPL_`, `GPL_`); anything that sets identity or constraints, or turns a step or checker off, is rejected.

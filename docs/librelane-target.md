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

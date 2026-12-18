# LibreLane target (IHP SG13G2)

`technology.id = "librelane"` builds a project with [LibreLane](https://github.com/librelane/librelane)
on an open PDK and judges the result with chipflow's own checks. It is the first
target that runs outside the confidential SCL kit, so anyone can reproduce it.

| | |
|---|---|
| Qualified | IHP SG13G2, `sg13g2_stdcell`, LibreLane 3.0.19, PDK commit `c4b8b4e5` (the one LibreLane 3.0.19 pins) |
| Accepted, not yet qualified | `sky130A`, `gf180mcuD` (build runs; a signoff blocker says no reference build exists) |
| Reference project | [`projects/counter-ihp`](../projects/counter-ihp): clock `tick`, sync active-low reset, 8-bit bus, no pad ring |
| Output | a macro (GDS, DEF, LEF, netlists, SPICE, SDC, SPEF) for integration, e.g. a Tiny Tapeout tile; no pad frame |

## How it works

1. **Project.** `chip.toml` states sources, clock, reset, I/O delays and loads, floorplan size and RTL tests
   ([counter example](../projects/counter-ihp/chip.toml)). Buses are declared once with `width`.
2. **Configuration.** chipflow writes one SDC from the project and points both `PNR_SDC_FILE` and
   `SIGNOFF_SDC_FILE` at it, so a constraint change reaches P&R and signoff STA. It sets every LibreLane
   checker to report without stopping the flow.
3. **Toolchain gate.** The toolchain file ([example](../toolchains/librelane-ihp.example.toml)) gives the LibreLane
   executable and version, the PDK checkout and commit, and the whole search path. `chipflow doctor` fingerprints
   LibreLane, Yosys, OpenROAD, Magic, Netgen, KLayout, Verilator, Ruby and OpenSTA and rejects a dirty or drifted PDK.
4. **RTL tests.** Each testbench runs in Icarus and prints one `PASS:` or `FAIL:` line per case; the count must equal
   `expected_passes`.
5. **Flow and checks.** LibreLane runs in `stages/librelane`. chipflow then reads its reports:

| Check | PASS needs | NOT RUN (exit 2) when |
|---|---|---|
| `lint`, `mapped_netlist` | zero lint, synthesis-check, unmapped-cell and latch counts | metric missing |
| `routing`, `layout_xor`, `antenna`, `power_connectivity` | zero router DRC, Magic/KLayout XOR, antenna and PDN counts | metric missing |
| `drc` | KLayout database for the right top cell with ≥1 rule category and 0 markers, matching the metric; Magic 0 | database missing, empty, invalid, no categories, count mismatch |
| `lvs` | exactly one Netgen final result, `Circuits match uniquely.`, all LVS counts 0 | report missing or ambiguous |
| `flow_constraints` | final SDC has the project clock and every declared I/O delay; every top port bit is constrained and every declared port exists; both SDC variables are chipflow's file; LibreLane's `check_setup` clean; no floating nets | LibreLane's SDC, port header or STA reports missing |
| `parasitic_*`, `timing_*`, `sdf_*` | chipflow's own SPEF checks and OpenSTA run, shared with every target; see [shared signoff checks](signoff-checks.md) | see there |
| `timing_crosscheck` (not required) | chipflow's worst slacks equal LibreLane's within 10 ps per corner; otherwise WARN | |
| `parasitic_validation` | always MANUAL: OpenRCX rules are not independently correlated | |

`signoff_ready` stays false: extraction correlation, routed (gate-level) simulation and a submission bundle are
listed as signoff blockers.

## Results on `counter-ihp` (18 Dec 2026, cloud Linux)

- Clean build: exit 0, all 22 required checks PASS in about 80 s. DRC 173 KLayout categories, 0 markers;
  LVS unique match; setup slack ≥ 10.4 ns and hold slack ≥ 0.22 ns over the three corners.
- Clock period 0.8 ns: exit 1, `timing_setup` and `timing_hold` FAIL.
- `en` constraint removed: exit 1, `flow_constraints` and `timing_coverage` FAIL.
- 17 unit tests cover the same rules with a scripted LibreLane stand-in, including truncated SPEF,
  empty DRC databases, count mismatches, LVS mismatches, missing artifacts and PDK drift.

## Setting up the environment

The reference setup, until Part 4 packages it as a container:

1. Tools from nixpkgs: `openroad`, `yosys`, `magic-vlsi`, `netgen-vlsi`, `klayout`, `verilator`, `iverilog`, `ruby`.
2. A Python venv on the **same Python version the tools embed** (3.14 for the nixpkgs builds above), created with
   `--system-site-packages` from a Python that has `tkinter`; then `pip install librelane==3.0.19`.
   Put the venv's `bin` first in `environment.path` and its site-packages in `environment.pythonpath`.
3. `git clone https://github.com/IHP-GmbH/IHP-Open-PDK` and check out `c4b8b4e5e7a05f375cca3815d51b3a37721fbf5c`.
   Newer PDK commits use variable names LibreLane 3.0.19 does not read.
4. Copy the example toolchain to `toolchains/local.librelane.toml` and run:

```bash
chipflow doctor --toolchain toolchains/local.librelane.toml --pdk ihp-sg13g2
chipflow validate projects/counter-ihp/chip.toml --toolchain toolchains/local.librelane.toml
chipflow build projects/counter-ihp/chip.toml --toolchain toolchains/local.librelane.toml
```

## Limits

- One clock, no bidirectional ports, no macros, no pad ring. Only the `nom` extraction corner is produced;
  STA uses it in the fast, typical and slow library corners.
- A design LibreLane cannot finish (for example, unroutable) ends as an infrastructure failure (exit 2), because
  LibreLane stops without complete reports.
- Project overrides are limited to tuning prefixes (`SYNTH_`, `FP_`, `PL_`, `GRT_`, `DRT_`, `CTS_`, `RSZ_`, `PDN_`,
  `DPL_`, `GPL_`); anything that sets identity or constraints, or turns a step or checker off, is rejected.

# Shared signoff checks

`chipflow.signoff` holds the parasitic and timing checks every target uses. A target hands over files; the
script, the parsing and the pass/fail rules are the same whichever flow made the layout.

| Check | PASS needs | NOT RUN (exit 2) when |
|---|---|---|
| `parasitic_artifact` | every SPEF has a header, the expected `*DESIGN`, `*D_NET` records and a final `*END` | SPEF missing, truncated or for another design |
| `parasitic_units` | `*T_UNIT`, `*C_UNIT`, `*R_UNIT`, `*L_UNIT` present, positive, known unit | |
| `parasitic_coverage` | every routed net of the target's DEF has a `*D_NET` in every SPEF | no routed net list |
| `timing_coverage` | in every corner: exactly the project clock at the project period; every netlist port bit has declared timing and every declared bit exists; `check_setup` (unconstrained endpoints, missing input delays, loops, unclocked) is empty; ≥1 endpoint; 0 unannotated drivers when SPEF is read | summary or reports missing or incomplete |
| `timing_setup`, `timing_hold` | worst slack ≥ 0 and 0 violating endpoints in every corner | slack not reported |
| `timing_limits` | 0 max-slew, max-capacitance and max-fanout violations in every corner | |
| `sdf_min`, `sdf_typ`, `sdf_max` | SDF per corner kind with version and timescale, balanced, an `INSTANCE` for every cell that has signal inputs and outputs, and a nonzero `IOPATH` delay | SDF missing or malformed |

Every timing message says which parasitics fed it. OpenSTA runs once per corner with
`read_lef` (if the engine needs it), Liberty, the routed netlist, the project's SDC and SPEF
(`chipflow/signoff/sta.py`). `python -I -m chipflow.signoff.runner plan.json` runs a plan as one stage command.

## Per target

| | LibreLane (IHP SG13G2) | SCL C1D |
|---|---|---|
| SPEF | LibreLane's OpenRCX `nom` SPEF | new `extraction` stage: OpenRCX with the kit's `rcx_rules` on the routed core |
| Netlist / SDC | LibreLane's final netlist; chipflow's generated SDC | routed core netlist; the P&R stage's SDC |
| Corners | fast 1.32 V −40 °C (min), typ 1.2 V 25 °C, slow 1.08 V 125 °C (max) | `core_min`, `core_typ`, `core_max` Liberty |
| Engine | `sta` from the toolchain path (fingerprinted) | `openroad` from the toolchain, with tech and cell LEFs |
| `parasitic_validation` | MANUAL: PDK rules, no independent correlation | FAIL by the profile's `[parasitics]` limitation `SCL-C1D-RCX-001` (the M1 reference: 0.1374 pF raw against a 26.915 pF estimate); timing is labelled diagnostic |
| Extra | `timing_crosscheck`: chipflow's worst slacks against LibreLane's per corner, WARN if they differ by more than 10 ps | |

## Results (18 Dec 2026)

- `counter-ihp`, real tools: exit 0. chipflow's STA gives setup slack 11.162 / 10.875 / 10.378 ns and hold slack
  0.224 / 0.457 / 0.864 ns (fast / typ / slow), equal to LibreLane's. 65 timed cells annotated in each SDF.
  An impossible 0.8 ns clock fails setup and hold (exit 1); removing the `en` constraint fails `timing_coverage`.
- SCL: the `extraction` and `sta` stages are covered by unit tests with a scripted OpenSTA and the real profile,
  but have **not run on the kit yet**. The S8 core-level STA is new evidence, not a reproduction of the
  project-specific full-chip run that found the input hold failures.

## Layer density (30 Dec 2026)

`chipflow.signoff.density` measures how much of the area each layer covers in a finished GDS and compares it with
the limits of the process, for `ihp-sg13g2`, `sky130A` and `gf180mcuD`. It is a separate command for now, not a
stage of `chipflow build`, and needs the `klayout` Python package:

```bash
python -m chipflow.signoff.density chip.gds --pdk ihp-sg13g2 --top uart_fifo --die-um 210 210
```

| Scope | Outside a limit | Use it for |
|---|---|---|
| `macro` (default) | WARN, exit 0 | a layout that will be placed on a larger die, where fill and the neighbours change the numbers |
| `die` | FAIL, exit 1 | the whole chip, fill included |

A missing or cut-off file, a wrong top cell, no shapes or another die size is NOT RUN (exit 2).

- chipflow does not add fill metal yet, so layouts it builds are expected to WARN: 12 of 16 IHP limits on both
  `uart-fifo` and `spi-regs`. Fill has to be added before a layout goes to a foundry.
- On those two layouts the check gives the same flags and densities as IHP's own KLayout density deck, and it
  agrees with all 12 of gf180mcu's own pass and fail test layouts (`CHIPFLOW_TEST_GF180_DENSITY` points the tests
  at them). The sky130 limits have only been tested on generated layouts.

## Simulation (19 Dec 2026)

`chipflow.signoff.sim` runs Icarus Verilog for every target; `python -I -m chipflow.signoff.simrun plan.json`
runs a plan as one stage command. Testbenches print one `PASS` line per check and declare `expected_passes`
and the DUT `instance` in `chip.toml` (`[verification] rtl_tests` for SCL, `rtl_tests` for LibreLane).

| Check | PASS needs | NOT RUN (exit 2) when |
|---|---|---|
| `rtl_tests` | every testbench prints exactly its `expected_passes` PASS lines and no FAIL | Icarus or the testbench missing, compile error, timeout |
| `routed_tests` | the same testbenches against the routed netlist with the PDK cell models: once with no delays, once per SDF corner (`-Tmin` for min, `-Tmax` for typ and max, `-ginterconnect`) | no routed netlist, cell models or SDF |
| `sdf_annotation_probe` | no SDF errors or unmatched cells, and the probe sees a nonzero first-output delay in every SDF run where the plain run sees zero | probe line missing |

Limits: Icarus ignores SDF `TIMINGCHECK` entries (counted and reported), so setup and hold stay with STA.
OpenSTA writes early::late triples with no typical value, so the typ run uses the late value. Edge-sensitive
`ifnone` paths in IHP cell models are removed in a recorded working copy, because Icarus rejects them.
On SCL the routed run wraps the core in a stand-in pad shell (pad inversion from the profile), recorded as a
signoff blocker, and uses the core-level SDFs from the `sta` stage.

- `counter-ihp`, real tools: exit 0 with 24 required checks. Routed runs pass with and without delays; the probe
  sees 0 ps without SDF and 243 / 363 / 573 ps (min / typ / max).
- S8: a smoke testbench (`projects/s8/tb/s8_smoke_tb.v`, SPI RAM model, LDI/ADI/XRI/OUT/JMP/HLT) passes 4/4 on
  the RTL. The SCL stages have **not run on the kit yet**. S8 still exits 2 until its project checks
  `s8.behavior` and `s8.sck_gate` get a stage, and exits 1 at best while `parasitic_validation` fails.

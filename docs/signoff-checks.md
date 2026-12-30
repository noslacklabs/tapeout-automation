# Shared signoff checks

`chipauto.signoff` holds the parasitic and timing checks every target uses. A target hands over files; the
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

Signoff requires one min, one typ and one max run in distinct directories, plus every extra corner the process names. Duplicate summary records,
invalid counts, an incomplete run or an explicit tool error in a log give NOT RUN. The generated
summary records the report inventory. Each reported path needs a startpoint, endpoint, matching
path type and slack status. A violation that contradicts clean counters gives NOT RUN. A reported
violating endpoint still fails timing when the displayed slack rounds to zero. OpenSTA summary
slacks are in seconds and are displayed in nanoseconds. Only a fully unannotated output with
no load can be exempt. A cell name alone cannot establish that exemption. An input alone on
a net with no ports fails coverage.

DEF and SPEF must identify the expected design. Unresolved name-map references in capacitor or
resistor nodes and nonpositive or nonfinite unit scales give NOT RUN. Equivalent positive scale
spellings have the same meaning. Blank lines and `//` comments may precede the SPEF header.

Every timing message says which parasitics fed it. Core STA runs once per corner with
`read_lef` (if the engine needs it), Liberty, the routed netlist, the project's SDC and SPEF
(`chipauto/signoff/sta.py`). `python -I -m chipauto.signoff.runner plan.json` runs a plan as one stage command.

## Corners per process

| | IHP SG13G2 | sky130A | gf180mcuD |
|---|---|---|---|
| Library corners | fast 1.32 V −40 °C, typ 1.20 V 25 °C, slow 1.08 V 125 °C | ff 1.95 V −40 °C, tt 1.80 V 25 °C, ss 1.60 V 100 °C | ff 5.50 V −40 °C, tt 5.00 V 25 °C, ss 4.50 V 125 °C |
| Extraction corners | nom (the PDK has one) | min, nom, max | min, nom, max |
| STA runs | 3 | 9 (each library with each extraction) | 9 |
| SDFs: min, typ, max | fast, typ, slow | ff+min, tt+nom, ss+max | ff+min, tt+nom, ss+max |

All of them use LibreLane's OpenRCX SPEFs, its final netlist, the SDC ChipAuto wrote and the `sta` program from the
toolchain file. `parasitic_validation` is MANUAL: the PDK's extraction rules have no independent correlation.
`timing_crosscheck` compares ChipAuto's worst slacks with LibreLane's per corner and warns above 10 ps.

## Results (18 Dec 2026)

- `counter-ihp`, real tools: exit 0. ChipAuto's STA gives setup slack 11.162 / 10.875 / 10.378 ns and hold slack
  0.224 / 0.457 / 0.864 ns (fast / typ / slow), equal to LibreLane's. 65 timed cells annotated in each SDF.
  An impossible 0.8 ns clock fails setup and hold (exit 1); removing the `en` constraint fails `timing_coverage`.
- Slacks on the other projects and processes: [acceptance results](acceptance.md#results-29-december-2026).

## Layer density (30 Dec 2026)

`chipauto.signoff.density` measures how much of the area each layer covers in a finished GDS and compares it with
the limits of the process, for `ihp-sg13g2`, `sky130A` and `gf180mcuD`. `chipauto build` runs it when the project
asks for [layer fill](librelane-target.md#layer-fill). For any other layout it is a separate command that needs the
`klayout` Python package:

```bash
python -m chipauto.signoff.density chip.gds --pdk ihp-sg13g2 --top uart_fifo --die-um 210 210
```

| Scope | Outside a limit | Use it for |
|---|---|---|
| `macro` (default) | WARN, exit 0 | a layout that will be placed on a larger die, where fill and the neighbours change the numbers |
| `die` | FAIL, exit 1 | the whole chip, fill included |

A missing or cut-off file, a wrong top cell, no shapes or another die size is NOT RUN (exit 2).

- Without fill a layout is expected to WARN: 12 of 16 IHP limits, 12 of 14 sky130 limits and 4 or 5 of 6 gf180 limits
  on `uart-fifo` and `spi-regs`. With `fill = true` both meet every limit on IHP and sky130, and 3 of 6 on
  gf180 ([why](librelane-target.md#layer-fill)). Fill has to be added before a layout goes to a foundry.
- On the two IHP layouts the check gives the same flags and densities as IHP's own KLayout density deck, and it
  agrees with all 12 of gf180mcu's own pass and fail test layouts (`CHIPAUTO_TEST_GF180_DENSITY` points the tests
  at them). The sky130 limits have not been compared with another tool. Fill counts there on both
  sets of layer numbers in the PDK, datatype 28 and datatype 99.

## Simulation (19 Dec 2026)

`chipauto.signoff.sim` runs Icarus Verilog for every target; `python -I -m chipauto.signoff.simrun plan.json`
runs a plan as one stage command. Testbenches print one `PASS` line per check and declare `expected_passes`
and the DUT `instance` in `chip.toml` (`[verification] rtl_tests`).

| Check | PASS needs | NOT RUN (exit 2) when |
|---|---|---|
| `rtl_tests` | every testbench prints exactly its `expected_passes` PASS lines and no FAIL | Icarus or the testbench missing, compile error, timeout |
| `routed_tests` | the same testbenches against the routed netlist with the PDK cell models: once with no delays, once per SDF corner (`-Tmin` for min, `-Tmax` for typ and max, `-ginterconnect`) | no routed netlist, cell models or SDF |
| `sdf_annotation_probe` | no SDF errors or unmatched cells, and the probe sees a nonzero first-output delay in every SDF run where the plain run sees zero | probe line missing |

Limits: Icarus ignores SDF `TIMINGCHECK` entries (counted and reported), so setup and hold stay with STA.
OpenSTA writes early::late triples with no typical value, so the typ run uses the late value. 
What ChipAuto changes in recorded working copies so that Icarus applies the PDK's delays:

- **Edge-sensitive `ifnone` paths**, which Icarus rejects, are dropped where the cell has a conditional path between the
  same pins. Where it has none (gf180's XOR and adder cells) the path stays and only the keyword goes, which means
  the same. Otherwise those cells would run without delay, and `sdf_annotation_probe` fails such a run.
- **Repeated SDF paths.** OpenSTA writes an XOR's rising-input and falling-input delays as two entries for the same
  pins, and Icarus keeps the last. Both get the largest late and the smallest early delay, so the simulation is never faster
  than the STA.
- **Models without a `timescale`** (gf180) get `1ns/1ps`. Icarus would read their delays as seconds.

- `counter-ihp`, real tools: exit 0 with 24 required checks. Routed runs pass with and without delays; the probe
  sees 0 ps without SDF and 243 / 363 / 573 ps (min / typ / max).
- Routed runs need Icarus 13: version 12 has no `-ginterconnect`, so the stage reports NOT RUN with that message.
- The routed netlist is simulated from a recorded copy with its internal vectors split into single wires, because
  Icarus can miss the wire delay of a bit in a partly driven vector.

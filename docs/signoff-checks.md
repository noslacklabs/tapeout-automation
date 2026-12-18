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

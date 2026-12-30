# SCL C1D target (optional)

You need this page only if you have the confidential SCL kit. Everything else in the documentation is about the open
processes and works without it. Installing ChipAuto, the container image and the packages never include kit data.

The `scl_c1d` target runs ChipAuto's own Yosys/OpenROAD/KLayout stages on the confidential SCL C1D 1.2 µm kit,
on the 2×2 mm frame. The kit is never fetched, copied into the repository or used in CI; every run needs a local
installation and a hand-written toolchain file (`toolchains/local.wsl.toml`). The process profile (pad frame, layers,
vias, rails, assembly and P&R values) holds kit values, so it is private too: see [the private profile](#the-private-profile).
Code lives in `tools/chipauto/chipauto/targets/scl_c1d/`: the profile loader and the stages.

Status: the stages below are in the repository and covered by unit tests on invented data. The recorded results are those of the
November 2026 milestones ([history](#history-and-evidence-scl-milestones-november-2026)). `parasitic_validation` fails by a limitation
recorded in the profile, so no SCL build can reach exit 0.

## Whole-chip timing

After routed core STA, `chip_sta` times the core and its used signal pads at board loads and delays.
Power pads and unused slots stay outside the timing model. Coverage lists the unused slots.
The stage requires separate checks for coverage, setup, hold, board slew, remaining electrical
limits and sensitivity to wire capacitance. Runs use up to `resources.threads` concurrent workers.
See [board timing](#scl-board-timing) for the corner matrix and evidence rules.
A passing sweep leaves `parasitic_validation` unchanged.

## The private profile

ChipAuto reads the profile from the file named by `CHIPAUTO_SCL_PROFILE`, or else from `profile-0.1.0.toml` in
`tools/chipauto/chipauto/targets/scl_c1d/`, which git ignores. Without it, SCL commands stop before any tool starts and
say where they looked. The open `librelane` target does not need it.

The keys are those of [the tests' stand-in profile](../tools/chipauto/tests/data/scl_profile_standin.toml). Every length,
position, layer number and electrical value in that file is invented, so it is good for the unit tests and wrong for a chip.

## Scope

The current scope is reusable across **designs within one supported technology profile**: synchronous, single-clock digital standard-cell designs on SCL C1D 1.2 µm, initially the 2×2 mm frame. The project interface supports ordered RTL files, contiguous one-dimensional packed buses, synchronous resets, explicit clock and I/O constraints, and pad/driver choices from the tested profile allowlist. WSL Ubuntu 24.04 on x86-64 with pinned tools is the reference environment; other Linux environments need separate installation qualification.

Other foundries and die sizes, arbitrary analog design, embedded memory macros, multiple clock domains, internal generated/gated clocks, asynchronous-reset flops, latches and bidirectional I/O are outside the first-release boundary. S8's externally gated SCK output is a project-specific exception with dedicated checks. Users supply and verify their circuit design; `chipauto` automates implementation and checks.

S8 is this target's reference project. See [supported configurations](supported-configurations.md) and the [first-release boundary](../BUILD_PLAN.md#objective-and-first-release-boundary).

---

## Flow architecture

The reusable engine coordinates immutable runs, deterministic tool invocations and strict stage contracts. Project inputs describe the chip; the technology profile supplies process and frame rules; the separate toolchain configuration supplies pinned tools and PDK locations.

```mermaid
flowchart TD
    subgraph Inputs ["1. Inputs & Toolchain Configuration"]
        RTL["RTL Sources<br/><code>*.v</code>"]
        CFG["Project Config<br/><code>chip.toml</code>"]
        PADS["Pad Mapping<br/><code>pads.toml</code>"]
        CONSTRAINTS["Clock & I/O Constraints<br/>in <code>chip.toml</code>"]
        PDK["Technology Profile & PDK<br/>(LEF, LIB, GDS, CDL)"]
        TC["Pinned Toolchain<br/><code>toolchain.toml</code>"]
    end

    subgraph Preflight ["2. Preflight & Semantic Validation (M2)"]
        VAL_TC["Toolchain & PDK<br/>Fingerprint Verification"]
        VAL_SYNTAX["Project Syntax &<br/>Schema-1 Check"]
        ELAB["Bounded Yosys<br/>Elaboration"]
        PAD_QUAL["Profile Pad<br/>Qualification Gate"]
    end

    subgraph PhysicalFlow ["3. Physical Implementation Pipeline (M3)"]
        TECH["Technology Staging<br/>& Profile Cell Allowlist"]
        WRAP["Core Wrapper & SDC<br/>Constraint Generation"]
        SYNTH["Synthesis &<br/>Mapped Connectivity Checks"]
        FLOORPLAN["Floorplan Generation<br/>& Driver Cell Placement"]
        PNR["OpenROAD Placement,<br/>CTS & Detailed Routing"]
        ROUT_VERIFY["Wire-to-Cell Overlap &<br/>Routing Cleanliness Check"]
        ASM["Profile Frame Assembly<br/>& Pad Substitution"]
        CDL["Hierarchical CDL<br/>Netlist Generation"]
        PWR_PROBE["KLayout Metal-Only<br/>Power Connectivity Probe"]
    end

    subgraph Outputs ["4. Physical Artifacts & Evidence Manifest"]
        GDS["artifacts/chip.gds"]
        CDL_OUT["artifacts/chip.cdl"]
        MAP_V["artifacts/mapped.v"]
        ROUT_V["artifacts/routed.v"]
        RESULT["builds/<run-id>/result.json<br/>(Stage Outcomes & Hashes)"]
    end

    RTL & CFG & PADS & CONSTRAINTS --> VAL_SYNTAX
    TC & PDK --> VAL_TC
    VAL_TC & VAL_SYNTAX --> ELAB
    ELAB --> PAD_QUAL

    PAD_QUAL --> TECH
    TECH --> WRAP --> SYNTH --> FLOORPLAN --> PNR --> ROUT_VERIFY --> ASM --> CDL --> PWR_PROBE

    PWR_PROBE --> GDS & CDL_OUT & MAP_V & ROUT_V & RESULT
```

---

## Supported technology profile: SCL C1D 1.2 µm

The current SCL profile provides a fixed 2000 µm × 2000 µm boundary with 16 peripheral pad sites (12 configurable signal pads and 4 dedicated power pads: 2× `PVDD01`, 2× `PVSS01`). Its standard-cell allowlist contains 24 cells. Standard cells are organized in horizontal rows with M1 power rails and M2 top/bottom power distribution rings. These are technology-profile properties, rather than requirements of every chip automation engine.

The pad-frame schematic below follows the profile. Signal cell choices and port assignments come from each project's `pads.toml`; S8's SCK gate and CTS hook belong to its project configuration.

```mermaid
flowchart TB
    subgraph Die ["SCL C1D 1.2 µm Die (2000 µm × 2000 µm Frame)"]
        direction TB
        subgraph NorthPads ["North Signal Pads (Slots 7 - 10)"]
            direction LR
            N10["Pad 10<br/>Signal"] ~~~ N9["Pad 9<br/>Signal"] ~~~ N8["Pad 8<br/>Signal"] ~~~ N7["Pad 7<br/>Signal"]
        end

        subgraph CoreArea ["Standard Cell Core & Routing Channels"]
            direction TB
            PWR_TOP["M2 Top Power Ring (VDD / VSS)"]
            ROW_N["Standard Cell Row N (M1 VDD / VSS Rails)"]
            LOGIC["Core Logic (24-Cell SCL Allowlist) + INVR04 Drivers"]
            CTS_NET["Clock Tree (DELBUF Buffers)"]
            ROW_1["Standard Cell Row 1 (M1 VDD / VSS Rails)"]
            PWR_BOT["M2 Bottom Power Ring (VDD / VSS)"]
            PWR_TOP --- ROW_N --- LOGIC --- CTS_NET --- ROW_1 --- PWR_BOT
        end

        subgraph WestPads ["West Pads (Slots 11 - 14)"]
            direction TB
            W11["Pad 11: Signal"]
            W14["Pad 14: VSS (PVSS01)"]
            W13["Pad 13: VDD (PVDD01)"]
            W12["Pad 12: Signal"]
        end

        subgraph EastPads ["East Pads (Slots 5, 6, 15, 16)"]
            direction TB
            E6["Pad 6: Signal"]
            E15["Pad 15: VDD (PVDD01)"]
            E16["Pad 16: VSS (PVSS01)"]
            E5["Pad 5: Signal"]
        end

        subgraph SouthPads ["South Signal Pads (Slots 1 - 4)"]
            direction LR
            S1["Pad 1<br/>Signal"] ~~~ S2["Pad 2<br/>Signal"] ~~~ S3["Pad 3<br/>Signal"] ~~~ S4["Pad 4<br/>Signal"]
        end
    end

    NorthPads --- CoreArea
    WestPads --- CoreArea
    CoreArea --- EastPads
    CoreArea --- SouthPads
```

### Physical flow execution and retry loop

The physical flow implements automated retries during detailed routing (`TritonRoute`) by incrementally tuning global route layer adjustments (`0.04 × attempt`) to eliminate router DRC violations before layout assembly. The CTS isolation/reconnection steps below apply when the project enables that hook, as S8 does. During placement, after `repair_design`, the flow buffers nets whose Liberty `fanout_load` total exceeds the driver's `max_fanout`. After clock tree synthesis it repairs hold with the margins `physical.hold_margin_ns` and `physical.input_hold_margin_ns` ([project format](project-format.md)). Repair works from placement estimates, and the STA stage after routing decides pass or fail.

```mermaid
flowchart TD
    START(["Start Physical Flow"]) --> TECH["Stage Technology<br/>Verify 15 PDK SHA-256 fingerprints & allowed cells"]
    TECH --> WRAP["Generate Core Wrapper<br/>Map pad pins to ports & insert INVR04 drivers"]
    WRAP --> SYNTH["Synthesis (Yosys 0.33)<br/>Verify 0 unmapped primitives & no direct P04 ties"]
    SYNTH --> FP["Floorplan Generation<br/>Derive core bounding box, tracks & pad terminals"]
    FP --> PLACE["Standard Cell Placement<br/>OpenROAD global & detailed placement"]
    PLACE --> CTS_ISO["Clock Gate Isolation<br/>Disconnect non-DFF clock pins during CTS"]
    CTS_ISO --> CTS["Clock Tree Synthesis<br/>TritonCTS buffer insertion"]
    CTS --> CTS_RECONN["Clock Gate Reconnection<br/>Restore gated clock connections"]
    CTS_RECONN --> ROUTE_INIT["Initialize Router<br/>Attempt = 0, layer adjustment = 0.0"]

    ROUTE_INIT --> ROUTE_EXEC["TritonRoute Detailed Route"]
    ROUTE_EXEC --> ROUTE_EVAL{"DRC Violations == 0?"}

    ROUTE_EVAL -- "Yes (Clean)" --> WIRE_CHECK["Wire Overlap Verification<br/>Verify routed DEF against cell layouts"]
    ROUTE_EVAL -- "No (Violations > 0)" --> RETRY_CHECK{"Attempt < Max Retries?"}

    RETRY_CHECK -- "Yes" --> RETRY_INC["Attempt = Attempt + 1<br/>Adjust layer margin (0.04 × Attempt)"] --> ROUTE_EXEC
    RETRY_CHECK -- "No" --> FAIL(["Flow Error: Router DRC unresolved"])

    WIRE_CHECK --> ASM["Top-Level GDS Assembly<br/>Instantiate 2×2 mm frame, core & pad cells"]
    ASM --> CDL_GEN["Generate CDL Schematic<br/>Hierarchical pin and transistor network"]
    CDL_GEN --> PWR_CHECK["KLayout Metal Power Probe<br/>Profile-derived VDD/VSS continuity points"]
    PWR_CHECK --> EMIT(["Emit Physical Artifacts<br/>Copy to artifacts/"])
```

---

## Worked example: S8 reference chip

S8 is a bit-serial 8-bit CPU and the reference project in [projects/s8](../projects/s8). It uses all 12 signal pads; counter-scl and pwm-scl also cover unused pads. Its RTL, pad map, constraints and enabled hooks exercise the shared engine on the SCL C1D profile; they do not define the engine's identity. The CPU source, `rtl/s8.v`, is private and not in this repository; [counter-scl](../projects/counter-scl) and [pwm-scl](../projects/pwm-scl) are complete. Layout pictures are not published, because they show the kit's cells and pads.

![S8 routing density](images/routing-density-light.png)
*S8 output: global and detailed route congestion map.*

---

## Quick start

Use **Python 3.11 or newer**. Run EDA commands in **WSL Ubuntu 24.04, x86-64**, with the pinned tools and PDK inputs configured in `toolchains/local.wsl.toml`. That file contains machine-specific paths and hashes; use the [toolchain recipe](../toolchains/README.md) and [pinned runtime reconstruction](../toolchains/milestone1/README.md) for environment details. Installing the Python package alone does not install the EDA tools or PDK. The presubmission stage also needs the separate `presubmit-check` package, which holds confidential SCL values and is not in this repository.

### Run the reference example

From the repository root, using the Python environment configured for those tools, run S8. This needs the private S8 source (see [projects/s8](../projects/s8)); without it, use `projects/counter-scl/chip.toml` in the same commands:

```bash
python -m pip install ./tools/chipauto
chipauto --version

# Check the pinned environment and run synthesis/geometry probes.
chipauto doctor --toolchain toolchains/local.wsl.toml --probe --run-root work/probes

# Check project structure without running EDA tools.
chipauto validate projects/s8/chip.toml --structure-only

# Run full semantic preflight: toolchain, elaboration and configuration.
chipauto validate projects/s8/chip.toml --toolchain toolchains/local.wsl.toml

# Run preflight and physical implementation.
chipauto build projects/s8/chip.toml --toolchain toolchains/local.wsl.toml
```

Each full validation or build creates a retained run under `projects/s8/builds/`. Runs include `result.json`, input and run manifests, and stage evidence. A successful physical implementation produces:

```text
artifacts/chip.gds
artifacts/chip.cdl
artifacts/mapped.v
artifacts/routed.v
```

A full S8 build now also runs OpenRCX extraction, the shared STA and RTL/gate-level simulation. It still **exits 2**, because S8's own required check `s8.behavior` has no stage yet, and at best exits 1 while `parasitic_validation` fails by the profile's recorded limitation `SCL-C1D-RCX-001`. Inspect `result.json` for individual stage and check outcomes. Exit 0 from validation covers preflight only; it does not certify a chip. See the [result contract](result-contract.md) for exit-code and evidence rules.

### Bring your own chip

Create a project directory for a design within the supported SCL C1D profile and supply:

- **RTL:** ordered `.v`/`.sv` sources, a top module, and any declared includes, defines and parameters.
- **`chip.toml`:** project and technology selection, clock/reset declarations, build settings, verification requirements and declared test/data dependencies.
- **`pads.toml`:** an explicit mapping for every profile signal slot, with allowed pad/driver choices or a supported unused-slot policy.
- **Constraints:** reviewed clock and min/max I/O timing, output loads and min/typ/max corners in the typed `chip.toml` fields. The engine generates stage-specific constraints from these values.

Follow the [project format](project-format.md) and [current validation contract](m2-validation-contract.md). Supply design-specific tests and dependencies as well; S8's CPU/RAM checks and electrical assumptions are specific to S8. The project-format example records the Milestone 1 structural contract and is not a physically qualified template.

For a project you create at `projects/my-chip`, use the existing commands:

```bash
chipauto validate projects/my-chip/chip.toml --structure-only
chipauto validate projects/my-chip/chip.toml --toolchain toolchains/local.wsl.toml
chipauto build projects/my-chip/chip.toml --toolchain toolchains/local.wsl.toml
```

No shared-engine edits are required for a supported chip. `chipauto init my-chip --target scl_c1d [--rtl ... --top ...]` writes `chip.toml` and `pads.toml` for you ([new projects](new-project.md)). New projects have the same verification limits described above.

## Starting an SCL project

```bash
chipauto init pwm-scl --target scl_c1d --rtl pwm.v --top pwm  # your RTL on the SCL 2x2 mm frame
```

`init` also writes `pads.toml`. Ports are placed on the profile's qualified slots: the clock on `IPAD30`, the reset on
`IPAD3D`, other inputs on `IPAD2D`, outputs on `OPAD04` with its `INVR04` driver; free slots keep the frame's shipped input
pad. Output loads start at 30 pF. A design with more than 6 input or 6 output bits (clock and reset count as inputs) is
refused with that limit named. The same limits apply to `chipauto spec` and the MCP server with `target = "scl_c1d"`.

## SCL reference projects

| Project | Design |
|---|---|
| [s8](../projects/s8) | bit-serial 8-bit CPU; its RTL is private |
| [counter-scl](../projects/counter-scl) | 4-bit counter written by `chipauto init` |
| [pwm-scl](../projects/pwm-scl) | the same three PWM files as pwm-ihp (a test checks they are identical) |

`scripts/acceptance.py --scl-toolchain toolchains/local.wsl.toml` adds counter-scl and pwm-scl to the acceptance builds and
expects exit 1 with `parasitic_validation` as the only failed check.

## SCL in the shared signoff

| | SCL C1D |
|---|---|
| SPEF | `extraction` stage: OpenRCX with the kit's `rcx_rules` on the routed core. When the extraction fails the comparison, `sta` uses a routed-length estimate. |
| Netlist / SDC | routed core netlist; the P&R stage's SDC |
| Corners | `core_*` and `pads_*` Liberty for min, typ and max (pad cells drive the inputs) |
| Engine | `openroad` from the toolchain, with tech and cell LEFs |
| `parasitic_validation` | FAIL by the profile's `[parasitics]` limitation `SCL-C1D-RCX-001` (the M1 reference: 0.1374 pF raw against a 26.915 pF estimate); timing is labelled diagnostic |

Coverage also checks unloaded pins against DEF connectivity. The routed simulation wraps the core in a stand-in pad
shell (pad inversion from the profile), recorded as a signoff blocker, and uses the core-level SDFs from the `sta` stage.
S8's smoke testbench (`projects/s8/tb/s8_smoke_tb.v`, SPI RAM model, LDI/ADI/XRI/OUT/JMP/HLT) passes 4/4 on the RTL. S8 exits 2 while nothing produces `s8.behavior` (a project check or group
can), and exits 1 at best while `parasitic_validation` fails.

On SCL, two delays for the same resolved port bit fail synthesis coverage. STA compares routed I/O
delays and loads with the implementation SDC across both edges and min/max. Equivalent split
assignments are accepted. Changed staged inputs, a changed plan, a conflicting run inventory or
a DEF net without connections give NOT RUN. Presubmission also requires an unchanged DRC input
and a report from the prepared checker version. Only an earlier failure in the same rule can
explain an omitted row. The qualified presubmission checker versions are 0.1.0 and 0.2.0.

The SCL assessor recomputes the comparison from the staged DEF, technology LEF and raw SPEF.
The total and a strict majority of named wire nets must each be within a factor of three of
the estimate. A zero on only one side counts as a mismatch. Two zeros agree. An exact
permutation of distinct net values also fails validation. A usable diagnostic estimate must
match the estimated capacitance on each named wire and reproduce the staged network rewrite.
The evidence includes the selected SPEF. A malformed or all-zero extraction blocks STA
because there is no usable network to rescale.

## SCL board timing

The required `chip_sta` stage runs after core STA. The wrapper connects the routed core to each used
signal pad through the pins described by its Liberty cell. The project clock propagates through its
pad. The waveform, uncertainty, input transitions, min/max I/O delays and output loads apply at the
board ports. The chip SPEF preserves the selected core network, including the wire from each pad to
the core. The stage reports the selected parasitics and keeps the core stage's failed ancestors.

| Required check | Pass condition |
|---|---|
| `chip_timing_coverage` | Every used pad appears once with its expected cell. Ports and clock match, timing endpoints exist, `check_setup` is clean and no pin is undriven. Only board inputs and the board pins of output pads may lack parasitics. The message lists those drivers and unused slots. |
| `chip_timing_setup`, `chip_timing_hold` | Nonnegative worst slack and zero violating endpoints in min, typ and max. |
| `chip_pad_slew` | At the specified load, every output pad is faster than its receiver's limit (`receiver_max_transition_ns`), or within the pad library's limit where the project names no receiver. |
| `chip_timing_limits` | No other slew violation and no capacitance or fanout violation anywhere, including pads. |
| `chip_timing_wire_bounds` | Setup and hold pass in all twelve additional runs. Slew and capacitance pass everywhere except the board pins of output pads. Fanout remains a baseline check because the wire sweep does not change it. |

There is no waiver for slew or other limits. A receiver limit applies only to an output pad's board pin, and a miss of
the library limit there stays in the message. The stage reports the worst pin, observed value,
limit and board load. Missing reports, incomplete paths or disagreement between violation rows
and per-type counters give NOT RUN. Only core STA writes SDF.

The sweep uses the routed netlist and Liberty directions to follow the clock through buffers and gates
to storage elements. Each wire's reference is the routed-length estimate or, when the raw extraction
passed the plausibility check, the larger of the two values. Light wires use one millionth of this
reference and heavy wires use 1.5 times it. Each of `light`, `heavy`, `clock_heavy` (light data) and
`clock_light` (heavy data) runs at all three corners. An unscalable routed wire, including one with
zero raw capacitance, or an incomplete run gives NOT RUN. These cases test sensitivity at the chosen
bounds. They do not validate extraction or replace `parasitic_validation`.

## Project checks and groups

`chipauto.signoff.project_checks` runs the check scripts a project declares
in `[[verification.project_check]]` and judges the groups declared in
`[[verification.group]]`; [project-format](project-format.md#project-checks-and-groups) gives the tables.
Each script is stage `project_<id>` on verified copies of the run files it
named (`mapped.v`, `routed.v`, `floorplan.json`, `design.json`, assembly
`chip.gds`/`chip.cdl`, STA per-corner SDFs, summaries and `sta-runs.json`,
kit Liberty/cell files), its RTL and include files, its `data` and
`python_path` files, fingerprinted `[[external]]` toolchain files, and the
toolchain tools it declared. A project check that reads `sta` outputs uses
`diagnostic_inputs = ("sta",)`: it still runs on `sta`'s verified recorded
files when `sta` fails with a `design` failure (such as `SCL-C1D-RCX-001`),
records `sta` in `failed_ancestors`, and stays blocked on an `infrastructure`
failure of `sta`. Groups judge such a member by its own verdict. Its report must hold exactly its declared
rows; a `clock.derived_outputs` check (such as S8's `s8.sck_gate`) is produced
by the `synthesis` stage and may not be claimed by a project check or group.

| Outcome | Exit | When |
|---|---|---|
| all member rows PASS | 0 | the script's report is complete and every staged input, tool program and the staging record are unchanged, and each row names evidence the script wrote |
| any row FAIL | 1 | the report is complete and a row shows a defect with evidence and complete input hashes |
| any row NOT RUN | 2 | the report is missing, truncated, contradictory or incomplete, evidence is staged-only or changed, a staged file or tool program changed, or no stage produces a required check (named by the `implementation` stage) |

After the physical and project stages, the build re-hashes every recorded
artifact of succeeded or design-failed stages; a changed file is an
`artifact_integrity` infrastructure failure (exit 2) and nothing is
published from that stage. Canonical artifacts are copied only from their
producer's verified record.

A group ([`evaluate_groups`](project-format.md#project-checks-and-groups)) is
judged after every other stage, in one `check_groups` stage: PASS when every
member passed, FAIL (exit 1) when every member has a verdict and one failed,
blocked behind the named ancestor stages when a member's stage was blocked
or failed without judging (exit 1 behind a design failure, 2 behind an
infrastructure or configuration one), and incomplete/NOT RUN (exit 2) when
a member is missing, duplicated, WARN, MANUAL, NOT APPLICABLE, NOT RUN in a
finished stage, or its evidence changed. A blocked group stage records no
group verdicts, including for groups whose members all judged.

## History and evidence (SCL milestones, November 2026)

These pages record how the SCL target was built and qualified. They describe the state at the time they were written
and are kept unchanged as evidence.

- [Milestone 1](milestone-1.md), [environment](m1-environment.md), [workarounds](m1-workarounds.md),
  [reference inventory](reference-inventory.md)
- [Milestone 2](milestone-2.md), [progress](milestone-2-progress.md), [verification](milestone-2-verification.md),
  [handoff](milestone-2-handoff.md)
- [Milestone 3](milestone-3.md), [verification](milestone-3-verification.md)
- [Milestone 4](milestone-4.md), [S8 downstream verification](s8-downstream-verification.md)
- [Getting started (WSL)](getting-started.md), [supported configurations](supported-configurations.md),
  [known limitations](known-limitations.md), [stage contracts](stage-contracts.md)
- The SCL `chip.toml` schema: [project format](project-format.md) and [validation contract](m2-validation-contract.md)

# Project contract, schema 1

`load_project(path)` resolves project-relative paths independently of the caller's
working directory and returns a frozen `ProjectConfig` with JSON-safe `to_dict()`
and an ordered `dependencies` tuple. The foundation rejects unknown keys,
unsupported versions, asynchronous reset declarations, missing inputs, unsafe
output roots, duplicate constraints and nonfinite timing values.

The following example describes the syntax. Electrical values are illustrative
inputs for a fixture, not qualified defaults for a new chip:

```toml
schema_version = 1
[project]
name = "counter"
top = "counter"
sources = ["counter.v"]
include_dirs = ["include"]
defines = ["WIDTH=4"]
parameters = { WIDTH = 4 }
extra_files = []
[technology]
id = "scl_c1d"
frame = "scl-c1d-2mm"
profile_version = "0.1.0"
top_cell = "OS0000"
mode = "development"
development_identifiers = true
[clock]
port = "tick"
period_ns = 100.0
waveform_ns = [0.0, 50.0]
transition_ns = 1.0
uncertainty_ns = 0.5
[reset]
port = "reset_high"
kind = "synchronous"
active = "high"
[io]
corners = ["min", "typ", "max"]
inputs = [{ port = "reset_high", min_ns = 1.0, max_ns = 3.0 }]
outputs = [{ port = "value[0]", min_ns = 1.0, max_ns = 5.0, load_pf = 10.0 }]
[pads]
mapping = "pads.toml"
[build]
root = "builds"
seed = 7
threads = 1
timeout_seconds = 60
[verification]
required_checks = ["counter.behavior"]
optional_checks = ["formal"]
manual_items = ["Confirm board loads"]
data = ["expected.json"]
```

All tables shown are required; optional project and verification arrays may be
omitted. Sources are ordered `.v`/`.sv` files. Include directories and files must
stay within the project after symlink resolution. Every file in declared include
directories is captured. Explicit `extra_files` and verification `data` capture
testbench/model/config dependencies. Complete discovered Verilog includes and
external test dependencies will need reconciliation by the elaboration adapters.

Clock/reset names are scalar Verilog identifiers. Data port constraints may use
explicit signed bus indices. The initial structural contract requires finite,
nonnegative input/output delays with min <= max, positive loads/transitions,
all three corners, and a min/max constraint for the synchronous reset. Clock
data delays are forbidden. Full RTL port/bus, state and clock coverage remain NOT RUN.
Parameter values are integer or single-line string; the future elaborator must
validate their supported Yosys representation before execution.

When `[project] parameters` is set, RTL simulation leaves the staged sources
untouched and writes a renamed copy of the file defining `top`
(`<top>__chipauto_impl`) alongside a generated wrapper carrying `top`. The
wrapper instantiates `u_chipauto_impl` with named overrides and checks each
parameter (`===`) and port width (`$bits`); a missing or mismatched record
leaves `rtl_tests` `NOT RUN` (exit 2). Every `rtl_tests` entry must declare
`instance` so the testbench top is selected explicitly, and internal
hierarchical paths inside the testbench shift one level down under
`u_chipauto_impl` (matching routed/SDF simulation).

`build.root` is a dedicated project subdirectory. It cannot contain an input or
overlap an include directory; execution additionally protects the PDK and package.
The profile minimum checks are always added. Projects can add requirements but
cannot mark a minimum check optional.

## Project checks and groups

A project can declare its own check scripts and check groups in the
`[verification]` table. These tables are supported for the `scl_c1d` target
only; the LibreLane loader rejects them, and the SCL adapter refuses a
non-SCL project with a clear error.

```toml
[[verification.project_check]]
id = "gate"
script = "checks/gate.py"
checks = ["counter.behavior"]
inputs = ["routed.v", "cells_verilog"]
tools = ["yosys"]
external = ["vendor_model"]
python_path = ["model"]
data = ["formal/counter.sby"]
env = { COUNTER_RAM = "1" }
timeout_seconds = 600.0

[[verification.group]]
id = "counter.all"
members = ["counter.behavior", "rtl_tests"]
```

Each `[[verification.project_check]]` names a Python script and the exact
check rows it must report; every row is a project-prefixed check id
(`<project.name>...`), claimed by at most one script. The script, its
`data` files and every file under its `python_path` directories are captured
as run dependencies and staged from the verified snapshot. The script runs
as stage `project_<id>` in a fresh directory with a clean environment, reads
its plan from `check-plan.json` there and writes `check-report.json` with
exactly the declared rows (schema version 1; each row `PASS` or `FAIL`, a
nonempty message, at least one nonempty evidence file written by the script,
and optional finite scalar `metrics`). Any contract violation — a missing,
extra or repeated row, a changed staged input or tool program, or evidence
that is only a staged/engine file or a copy of one — leaves every row of
that script NOT RUN (exit 2), never a partial verdict. A complete report
with a `FAIL` row is a design failure (exit 1). Check scripts are the
project's own trusted code and are not sandboxed; the engine verifies its
staged and recorded files, and after the stages it re-hashes every recorded
artifact before groups judge evidence or anything is published.

`inputs` names verified files of the run: `design.json` (elaboration),
`mapped.v` (synthesis), `routed.v` and `floorplan.json` (pnr), `chip.gds`
and `chip.cdl` (assembly, named from `technology.top_cell`), `sdf_min`,
`sdf_typ` and `sdf_max`, `sta_runs.json` and `sta_summary_min`,
`sta_summary_typ`, `sta_summary_max` (the `sta` stage's per-corner folders;
there is no whole-chip `chip.v` or `timing.json`), and the toolchain kit
files `cells_verilog`, `core_min_lib`, `core_typ_lib`, `core_max_lib`,
`pads_min_lib`, `pads_typ_lib` and `pads_max_lib`. RTL sources and include
files are always staged. When a check uses core files together with
assembly or STA files, the core files must be the ones the assembly stage
was built from. `tools` names toolchain tools the script may run by name
(undeclared configured tools are refused by name on its PATH), and
`external` names `[[external]]` files in the toolchain file — tables with
`id`, `path` and a SHA-256 fingerprint, resolved beside the toolchain file
and checked by `doctor`. External files are staged under `external/` and
their hashes are recorded like every other judged input.

Every `clock.derived_outputs[].check` is produced by the `synthesis` stage,
so a project check or group may not claim it. Required checks that no stage
or group produces (for example, a project's own `s8.behavior` check) are named
by the build's `implementation` stage and keep the build incomplete (exit 2).

Each `[[verification.group]]` names a new project-prefixed check that
passes only when every member passed, fails when a member with a verdict
failed, is blocked behind the stage that stopped a member (exit 1 behind a
design failure, 2 behind an infrastructure one), or is incomplete — and
then NOT RUN — when a member has no verdict, several, or changed evidence
(exit 2). See [the SCL page](scl-target.md#project-checks-and-groups)
for the outcome rules.

At this stage `pads.mapping` is captured as an external input, with its semantics
explicitly unqualified. No pad cell, driver, polarity or unused-slot policy has
been approved by this loader. Full validation stays incomplete until every slot
is accounted for against a tested frame profile. The example is not an acceptance
counter project and does not establish supported electrical/physical behavior.

On `scl_c1d`, an entry in `io.outputs` may add `receiver_max_transition_ns`, the slowest edge the
chip on the board accepts at that output, measured from 10 % to 90 %. `chip_pad_slew` then judges
that pad against it instead of the pad library's limit, and still reports a miss of the library limit. Take the
value from the receiver's datasheet. An assumed value belongs in `manual_items`.

Optional `physical.clock_max_fanout` (integer 2 to 100, unset by default) is
supported only on `scl_c1d`: when set, the P&R script emits
`set_max_fanout <n> [current_design]` immediately before `clock_tree_synthesis`
and records the value in `pnr_config.json`; when unset, the script is unchanged.
The `librelane` target rejects this key.

Optional `physical.hold_margin_ns` (number 0 to 10, default `0.5`) is the slack
that hold repair aims for after clock tree synthesis. Optional
`physical.input_hold_margin_ns` (number 0 to 20, default `3.0`) is the larger
margin used for data input paths during that repair. It covers the delay
difference between the clock pad and a faster data pad, which core STA does not
see and so does not check. The margin is never written to an SDC file; if it is
smaller than `hold_margin_ns`, `hold_margin_ns` is used. Both keys are supported
only on `scl_c1d`, and the `librelane` target rejects them. Repair works from
placement estimates; the STA stage after routing decides pass or fail.

`clock.transition_ns` is the edge at the pad pin: the clock and the data inputs
are driven by their pad cell. Pad propagation delay is not in core timing.

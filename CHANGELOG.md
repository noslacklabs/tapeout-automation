# Changelog

## Unreleased (0.2.0.dev4)

### Renamed to ChipAuto (29 December 2026)

The tool was called chipflow until now; nothing was published under that name. The command, Python package, MCP server,
images and Nix packages are `chipauto`, environment variables start with `CHIPAUTO_`, and the format identifiers are
`chipauto.spec/1`, `chipauto.agent.log/1` and `chipauto.dataset/1`. There is no alias: rename the first line of a
`spec.toml`, a `.chipflow-draft` file and any `CHIPFLOW_` variable you set, and run the setup script again. Records of
earlier runs keep the old name: `reference/`, `toolchains/milestone1/`, `docs/milestone-*.md`, the script that replays that environment, and
the file names of old wheels.

### Three open processes and ready-made images (29 December 2026)

Added:

- sky130A and gf180mcuD are qualified next to IHP SG13G2: pinned `chipauto pdk install`, nine signoff corners, the full
  KLayout DRC deck, a counter and a PWM project each, and planted defects that must fail ([results](docs/acceptance.md)).
- `scripts/layout_defects.py`: a narrow metal strip and a swapped flip-flop pin must fail DRC and LVS on every process.
- One container image per process, a third of the old size, and a workflow that tests them and can publish them on request.
  They are not published yet.
- `--pdk` on `chipauto init` and the MCP server's `create_project`; its default comes from `CHIPAUTO_PDK`.

Changed:

- The setup script takes the processes to install and writes `toolchain.toml` (it was `librelane-ihp.toml`).
- The README and guides cover the open processes. Everything about SCL is on [one optional page](docs/scl-target.md).
- A private SCL profile in a working copy is left out of wheels and images. After installing such a wheel, name the
  profile in `CHIPAUTO_SCL_PROFILE`.

Fixed:

- Cells whose only delay path is an edge-sensitive `ifnone` (gf180 XOR and adders) ran without delay in routed simulation.
- Where OpenSTA writes two delays for the same pins, Icarus used the last, which could be the faster one.

### SCL whole-chip timing

- Added six required checks for pad and core timing at board loads, including output pad slew
  and a twelve-run wire capacitance sweep. The sweep preserves the separate extraction verdict.
- Optional `receiver_max_transition_ns` on SCL outputs judges output pad edges against the chip that receives them.
- SDF, SPEF, DEF and simulation evidence is read with stricter, linear-time parsers. A slack without a
  timing path, unbalanced SDF or unreadable cell models give NOT RUN.

### Project checks and stricter evidence (28 December 2026)

Added:

- `[[verification.project_check]]`: a project's own check scripts run as stages on verified copies of the run's files,
  and `[[verification.group]]` combines checks under one name ([format](docs/project-format.md#project-checks-and-groups)).
  SCL target only. A check on STA files still runs when `sta` fails on a design defect.
- `[[external]]` files in the toolchain file, fingerprinted like the tools.
- SCL place and route repairs hold after clock tree synthesis (`physical.hold_margin_ns`, and
  `physical.input_hold_margin_ns` for input paths) and buffers nets over the driver's limit by Liberty load weight.
- The SCL clock and data inputs are driven by their pad cell, with `clock.transition_ns` as the edge at the pad pin.
  It used to be an ideal edge at the core.
- Parameter overrides reach the RTL tests on both targets, and `physical.clock_max_fanout` on SCL.
- `report --verify` also checks the result for contradictions, and `report --out` refuses to overwrite evidence.
- presubmit-check 0.2.0 is accepted alongside 0.1.0.

Fixed:

- Missing, truncated, changed or contradictory evidence could pass, stop the build with a traceback or be reported as a
  design defect in assembly, place-and-route, extraction, STA, simulation and synthesis. It is now NOT RUN, exit 2.
- The comparison of extraction with the routed-length estimate is recomputed from the DEF, LEF and SPEF files.
- STA counts output pins the netlist leaves out as unloaded, using OpenSTA's own query instead of a name pattern.
- A changed input snapshot or recorded artifact is found before groups are judged and before anything is published.
- Loader errors name the file, and bad encodings or huge numbers no longer end in a traceback.

### SCL stage fixes

Fixed:

- A tool configured as a virtualenv link ran as the system program and lost the virtualenv's packages.
- Projects with unused pads stopped in place-and-route, and their pads were missing from the LVS schematic.
- STA had no pad libraries, so it stopped on the SDC's driving cells.
- Flip-flop outputs that drive nothing were reported as drivers without parasitics.
- The delay probe never ran on SCL, because results did not say which runs had SDF. It now also fails when an SDF
  run shows no output change.
- An SCL build could only end with exit 2, even when all checks had run.
- The S8 smoke test samples its output half a clock after the edge, so bits that switch at different times count once.

Added: a check of the extracted total against a routed-length estimate. When they are more than 3 times apart,
STA uses the estimate and says so. `parasitic_validation` keeps its own verdict.

### Added

- `fill = true` under `[floorplan]` adds layer fill to the finished layout, before DRC and LVS, with a required
  `fill` check of the fill rules and that nothing else changed, and a `density` check. Both larger examples build with
  exit 0 on all three processes. They meet every density limit on IHP SG13G2 and sky130A, and 3 of 6 on gf180mcuD, where
  the foundry's fill rules leave too little room. Timing does not include the capacitance of fill ([layer fill](docs/librelane-target.md#layer-fill)).
- `python -m chipauto.signoff.density`: layer density of a finished GDS against the limits of IHP SG13G2, sky130A
  or gf180mcuD ([signoff checks](docs/signoff-checks.md#layer-density-30-dec-2026)). `chipauto build` runs it on
  layouts with fill.
- Two larger open examples, `projects/uart-fifo` and `projects/spi-regs`, with 34 planted bugs that their
  testbenches catch. Both build with exit 0 on all three open processes ([acceptance projects](docs/acceptance.md#larger-examples)).

- `datasets/seed-v2`: 184 checked decisions (209 with unverified ones) from 115 agent sessions on ten public
  designs, eight of them new in `scripts/seed-designs` with specs, RTL and self-checking testbenches;
  `scripts/seed_runs.py --set designs` plants die, clock, hold, density and RTL problems through the guided flow.
  The training recipes now read seed-v2.

- Guided flow for any AI agent: `chipauto spec questions|check|create` and the MCP tools `spec_questions`,
  `check_spec`, `create_project`, `agent_loop` and `finish_project`, plus the MCP prompt `design_chip`. A spec file
  (`chipauto.spec/1`) holds what the person asked for; a draft project gets an RTL skeleton, a testbench with one
  check per behaviour and an `AGENTS.md`. Pin budgets are checked per target.
- `--json` on `build`, `init` and `agent`, and `report --format json`, for agents that drive the CLI.
- `AGENTS.md` and `CLAUDE.md` at the repository root; MCP setup for Claude Code, Codex CLI, Cursor, OpenCode,
  Gemini CLI and VS Code in `docs/ai-agents.md`.
- `chipauto agent --model-url URL --model NAME`: a model behind any OpenAI-compatible server decides the fix loop,
  in the training format; every answer is checked and the rules decide when it cannot be used.

- `chipauto dataset export`: agent run logs to chat-format JSONL for LoRA fine-tuning (TRL and LLaMA-Factory),
  with a manifest. Keeps whole passing paths and every stop, leaves out changes from failed sessions and SCL runs
  by default, strips absolute paths and checks every example.
- `chipauto dataset score`: compares a model's replies with an exported split (valid, same decision, exact edits).
- `scripts/seed_runs.py` and `datasets/seed-v1` (24 examples from 14 planted-problem runs on the open PDK), and
  LoRA recipes for Qwen2.5-Coder-7B / Qwen3-8B under `training/` (not yet run).
- The agent log now records the specification and the implementation settings of every attempt.
- Licensed under Apache-2.0 (`LICENSE`, `NOTICE`), carried in the wheel's metadata; the seed dataset too.
- `chipauto agent`: builds, reads the result, applies one rule and builds again in attempt copies; rules for
  floorplan and power-grid errors (with `--allow-floorplan`), setup, hold, routing and antenna failures, and
  handoffs (`needs_rtl_change`, `needs_spec_change`, `needs_review`) when tuning cannot help. No model calls.
- `chipauto mcp`: a Model Context Protocol server over stdio with nine tools (build, report, read, attempts,
  write, diff, suggest). It reads only under `--root`, writes only to its attempts and refuses any change to the
  clock, reset, I/O, technology, tests or testbenches unless started with `--allow-spec-changes`.
- A JSON Lines run log (`chipauto.agent.log/1`) of every attempt, decision and tool call, for review and training data.

### Fixed

- Gate-level timing simulation: OpenSTA writes some SDF conditions without parentheses (`COND B1 == 1'b0`),
  which Icarus rejects and then stops annotating delays, so `routed_tests` and `sdf_annotation_probe` failed on
  designs whose cells have conditional delays (an ALU, a FIFO, a multiplier). ChipAuto now simulates with a
  recorded copy of each SDF with those conditions parenthesized. Found by the dataset seed designs.
- `timing_coverage` and `flow_constraints` failed or stopped on designs where clock tree synthesis adds a dummy
  load cell (`clkload<N>`), whose output drives nothing and so has no parasitics. Those cells are now ignored;
  any other driver without parasitics is still reported, by name. Found by the guided-flow test.
- `timing_coverage` and `flow_constraints` compared clock periods exactly, so a 9.4 ns clock failed because
  OpenSTA reads it back as 9.400001 ns. Periods now match within a relative 1e-5. Found by the seed runs.

## 0.1.0 (19 December 2026)

The first release. ChipAuto now runs on an open PDK as well as the SCL kit, checks every build itself
(physical, parasitics, timing, SDF and simulation), installs in one step and runs in CI.

### What is qualified

- **LibreLane target on IHP SG13G2** (LibreLane 3.0.19, IHP-Open-PDK `c4b8b4e5e7a0`): `counter-ihp` and the
  three-file `pwm-ihp` build with exit 0 and all 24 required checks passing, on a fresh Linux host, offline in the
  Docker image and in CI on every push. Two planted defects (a one-tick PWM duty error and an 0.8 ns clock) exit 1,
  each caught by the checks named for it.
- **Clean install:** the 0.1.0 wheel installs into a fresh Python 3.11 environment with no source tree, and the
  test suite passes against the installed package.

### Added

- Implementation targets, selected by `technology.id`: `librelane` (new) and `scl_c1d` (the original flow, moved
  into `chipauto/targets/scl_c1d/` with its frame, layer, rail, assembly and P&R values read from the profile;
  equivalence tests show the generated scripts are unchanged).
- Shared signoff for every target (`chipauto/signoff/`): SPEF checks, ChipAuto's own OpenSTA run over three
  corners (`timing_coverage`, `timing_setup`, `timing_hold`, `timing_limits`), SDF per corner, RTL and routed
  gate-level simulation in Icarus with and without SDF, and an SDF annotation probe.
- SCL stages for OpenRCX extraction, STA and simulation (with stand-in pad logic), not yet run on the kit.
- `chipauto pdk install` / `pdk list`: shallow fetch of the pinned open-PDK commit, checked and idempotent.
- `chipauto toolchain init`: finds the tools and writes the toolchain file; `CHIPAUTO_TOOLCHAIN` as the default.
- `scripts/setup-open-toolchain.sh`, `nix/flake.nix` (tools pinned to the exact builds of the reference run),
  `nix/librelane-requirements.txt` (hash-locked), and `docker/Dockerfile` (base image pinned by digest).
- `chipauto init`: a starter project, or a project around existing RTL with ports read by Yosys, constraints for
  every port, a starter testbench and, for SCL, a pad map on the profile's qualified slots. Every guess is listed
  under `manual_items`.
- `chipauto report`: verdict, problems first, size, timing per corner with an Fmax estimate, every check, blockers
  and artifacts, as text, Markdown or one HTML file; `--verify` rechecks hashes and `--exit-code` serves CI.
- Projects `pwm-ihp`, `counter-scl`, `pwm-scl`; `scripts/acceptance.py`.
- CI (`.github/workflows/ci.yml`): unit tests on Python 3.11 to 3.14 and on Windows, and the acceptance builds.
- Documentation: new README, quickstart, installing, new projects and reports, adding a target, acceptance, CI,
  SCL target, and a docs index; a test keeps every link, path and command in the docs valid.

### Fixed

- `timing_coverage` was listed twice in place of a required check in the LibreLane minimum (found in Part 4).
- Tcl and Verilog paths are written with forward slashes on every OS; git's read-only files are removed on Windows.
- A Python 3.11 syntax error in the HTML report.

### Known limitations

- No build is signoff-ready: `signoff_ready` is always false, and each result lists what remains (extraction
  correlation, Icarus ignoring SDF timing checks, no submission bundle).
- SCL: the new extraction, STA and simulation stages and the counter-scl and pwm-scl builds have not run on the
  kit. S8 still exits 2 until its `s8.behavior` and `s8.sck_gate` checks get a stage, and no SCL build can exit 0
  while `parasitic_validation` fails by the recorded limitation `SCL-C1D-RCX-001`.
- One clock, no bidirectional ports, no macros. x86-64 Linux only for the open toolchain; sky130 and gf180 are
  accepted but not qualified and have no installer pin.
- The Docker image (7.9 GB) is not published to a registry; build it from `docker/Dockerfile`.

## Before 0.1.0

0.1.0.dev1 to dev5 (November 2026) built the SCL C1D flow through Milestones 1 to 3 and the DRC, LVS and
presubmission adapters of Milestone 4 on the S8 reference chip. Their records are listed as history in the
[docs index](docs/README.md).

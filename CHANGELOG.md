# Changelog

## Unreleased (0.2.0.dev4)

### Added

- `python -m chipflow.signoff.density`: layer density of a finished GDS against the limits of IHP SG13G2, sky130A
  or gf180mcuD ([signoff checks](docs/signoff-checks.md#layer-density-30-dec-2026)). Not part of `chipflow build`
  yet, and chipflow does not add fill metal yet.
- Two larger open examples, `projects/uart-fifo` and `projects/spi-regs`, with 34 planted bugs that their
  testbenches catch. Both build with exit 0 on IHP SG13G2; their sky130 and gf180 files have not been through
  layout yet ([acceptance projects](docs/acceptance.md#larger-examples)).

- `datasets/seed-v2`: 184 checked decisions (209 with unverified ones) from 115 agent sessions on ten public
  designs, eight of them new in `scripts/seed-designs` with specs, RTL and self-checking testbenches;
  `scripts/seed_runs.py --set designs` plants die, clock, hold, density and RTL problems through the guided flow.
  The training recipes now read seed-v2.

- Guided flow for any AI agent: `chipflow spec questions|check|create` and the MCP tools `spec_questions`,
  `check_spec`, `create_project`, `agent_loop` and `finish_project`, plus the MCP prompt `design_chip`. A spec file
  (`chipflow.spec/1`) holds what the person asked for; a draft project gets an RTL skeleton, a testbench with one
  check per behaviour and an `AGENTS.md`. Pin budgets are checked per target.
- `--json` on `build`, `init` and `agent`, and `report --format json`, for agents that drive the CLI.
- `AGENTS.md` and `CLAUDE.md` at the repository root; MCP setup for Claude Code, Codex CLI, Cursor, OpenCode,
  Gemini CLI and VS Code in `docs/ai-agents.md`.
- `chipflow agent --model-url URL --model NAME`: a model behind any OpenAI-compatible server decides the fix loop,
  in the training format; every answer is checked and the rules decide when it cannot be used.

- `chipflow dataset export`: agent run logs to chat-format JSONL for LoRA fine-tuning (TRL and LLaMA-Factory),
  with a manifest. Keeps whole passing paths and every stop, leaves out changes from failed sessions and SCL runs
  by default, strips absolute paths and checks every example.
- `chipflow dataset score`: compares a model's replies with an exported split (valid, same decision, exact edits).
- `scripts/seed_runs.py` and `datasets/seed-v1` (24 examples from 14 planted-problem runs on the open PDK), and
  LoRA recipes for Qwen2.5-Coder-7B / Qwen3-8B under `training/` (not yet run).
- The agent log now records the specification and the implementation settings of every attempt.
- Licensed under Apache-2.0 (`LICENSE`, `NOTICE`), carried in the wheel's metadata; the seed dataset too.
- `chipflow agent`: builds, reads the result, applies one rule and builds again in attempt copies; rules for
  floorplan and power-grid errors (with `--allow-floorplan`), setup, hold, routing and antenna failures, and
  handoffs (`needs_rtl_change`, `needs_spec_change`, `needs_review`) when tuning cannot help. No model calls.
- `chipflow mcp`: a Model Context Protocol server over stdio with nine tools (build, report, read, attempts,
  write, diff, suggest). It reads only under `--root`, writes only to its attempts and refuses any change to the
  clock, reset, I/O, technology, tests or testbenches unless started with `--allow-spec-changes`.
- A JSON Lines run log (`chipflow.agent.log/1`) of every attempt, decision and tool call, for review and training data.

### Fixed

- Gate-level timing simulation: OpenSTA writes some SDF conditions without parentheses (`COND B1 == 1'b0`),
  which Icarus rejects and then stops annotating delays, so `routed_tests` and `sdf_annotation_probe` failed on
  designs whose cells have conditional delays (an ALU, a FIFO, a multiplier). chipflow now simulates with a
  recorded copy of each SDF with those conditions parenthesized. Found by the dataset seed designs.
- `timing_coverage` and `flow_constraints` failed or stopped on designs where clock tree synthesis adds a dummy
  load cell (`clkload<N>`), whose output drives nothing and so has no parasitics. Those cells are now ignored;
  any other driver without parasitics is still reported, by name. Found by the guided-flow test.
- `timing_coverage` and `flow_constraints` compared clock periods exactly, so a 9.4 ns clock failed because
  OpenSTA reads it back as 9.400001 ns. Periods now match within a relative 1e-5. Found by the seed runs.

## 0.1.0 (19 December 2026)

The first release. chipflow now runs on an open PDK as well as the SCL kit, checks every build itself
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
  into `chipflow/targets/scl_c1d/` with its frame, layer, rail, assembly and P&R values read from the profile;
  equivalence tests show the generated scripts are unchanged).
- Shared signoff for every target (`chipflow/signoff/`): SPEF checks, chipflow's own OpenSTA run over three
  corners (`timing_coverage`, `timing_setup`, `timing_hold`, `timing_limits`), SDF per corner, RTL and routed
  gate-level simulation in Icarus with and without SDF, and an SDF annotation probe.
- SCL stages for OpenRCX extraction, STA and simulation (with stand-in pad logic), not yet run on the kit.
- `chipflow pdk install` / `pdk list`: shallow fetch of the pinned open-PDK commit, checked and idempotent.
- `chipflow toolchain init`: finds the tools and writes the toolchain file; `CHIPFLOW_TOOLCHAIN` as the default.
- `scripts/setup-open-toolchain.sh`, `nix/flake.nix` (tools pinned to the exact builds of the reference run),
  `nix/librelane-requirements.txt` (hash-locked), and `docker/Dockerfile` (base image pinned by digest).
- `chipflow init`: a starter project, or a project around existing RTL with ports read by Yosys, constraints for
  every port, a starter testbench and, for SCL, a pad map on the profile's qualified slots. Every guess is listed
  under `manual_items`.
- `chipflow report`: verdict, problems first, size, timing per corner with an Fmax estimate, every check, blockers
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

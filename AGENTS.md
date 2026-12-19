# Notes for coding agents

Read by Codex, Cursor, OpenCode, Gemini CLI, Copilot, Claude Code (through `CLAUDE.md`) and other agents that
open this repository. People: see [README.md](README.md).

## What this is

`chipflow` (in `tools/chipflow`) turns a chip project (RTL, `chip.toml`, constraints and tests) into a layout and
a verdict: exit 0 when every required check passes, 1 when the design fails a check, 2 when a check did not run.
Targets: `librelane` (open IHP SG13G2 PDK) and `scl_c1d` (needs the confidential SCL kit, which is never in this
repository).

## Designing a chip from a description

Use the guided flow, from the CLI (every command below prints JSON) or the MCP server (`chipflow mcp`, tools
`spec_questions`, `check_spec`, `create_project`, `build`, `report`, `agent_loop`, `finish_project`; prompt
`design_chip`):

1. `chipflow spec questions --json`: ask the person these questions; keep to the target's pin and clock limits.
2. Write their answers as `spec.toml` (the `example` in that output shows the format), then
   `chipflow spec check spec.toml --json` until `ok` is true.
3. `chipflow spec create spec.toml <new-dir> --json`: a draft project with an RTL skeleton (exact ports) and a
   testbench with one check per behaviour.
4. Write the RTL and complete the checks (one `PASS:`/`FAIL:` line each), then `chipflow build <dir>/chip.toml --json`
   and fix until exit 0. For timing or floorplan failures: `chipflow agent <dir> --json --allow-floorplan`.
5. Show the person the testbench; then delete `<dir>/.chipflow-draft`.

Never change the clock, ports, reset, target or behaviours on your own: they are the person's decisions. Ask,
edit `spec.toml`, and run `chipflow spec create spec.toml <dir> --replace`.

## Working on chipflow itself

- Tests: `cd tools/chipflow && python -m unittest discover -s tests` (no EDA tools needed; Icarus tests run when
  `CHIPFLOW_TEST_IVERILOG_BIN` is set). Every command shown in the current docs is checked by `tests/test_docs.py`.
- A real build needs the pinned toolchain: `scripts/setup-open-toolchain.sh`, then
  `chipflow build projects/counter-ihp/chip.toml` (see [docs/install.md](docs/install.md)).
- Keep out of git: `toolchains/local*.toml`, `projects/*/builds/`, `agent-runs/`, anything from the SCL kit.
- The specification sections of a `chip.toml` (`[clock]`, `[reset]`, `[io]`, `[technology]`, `[pads]`,
  `[verification]` and the testbenches) define the chip; agent tooling must never change them silently.
- More: [docs/ai-agents.md](docs/ai-agents.md) (agent setup), [docs/agent.md](docs/agent.md) (fix loop and MCP
  guards), [docs/dataset.md](docs/dataset.md) (training data).

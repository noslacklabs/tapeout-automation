# Agents: `chipflow agent` and `chipflow mcp`

To design a new chip from a description with any AI agent, start with [AI agents](ai-agents.md). This page
covers the fix loop and the server's guards.

Two ways to let software run the flow, read the result and try again. Both work on **attempt copies** and never
edit the original project, and both keep one line between what an agent may change and what it may not:

| An agent may change (implementation) | An agent may never change (specification) |
|---|---|
| RTL (`rtl/`) | `[clock]`, `[reset]`, `[io]`, `[technology]`, `[pads]` |
| LibreLane tuning (`[librelane]`, the same allowed prefixes as any project) | `[verification]` and every testbench file |
| the floorplan size, when allowed | the project's name and top module |

A change to the right-hand column is a different chip, so it is a human decision: `chipflow mcp` refuses it
unless started with `--allow-spec-changes`, and the rule policy never makes one.

## `chipflow agent`: the built-in retry loop

```bash
chipflow agent projects/pwm-ihp --out agent-runs --max-attempts 5
chipflow agent projects/pwm-ihp --out agent-runs --allow-floorplan
```

It builds the project, reads the result and applies one rule, then builds again, until every required check passes,
a rule says only a person can fix it, or `--max-attempts` runs out. No model is called. The rules:

| Failure | What the rule does | Ends when |
|---|---|---|
| `rtl_tests` FAIL | stops: `needs_rtl_change` (no setting fixes behaviour) | at once |
| flow stopped at a floorplan or power-grid error (`PDN-`, `GPL-`, `DPL-`, `IFP-`, `PPL-`, `TAP-`) | grows the die by 25% (only with `--allow-floorplan`; otherwise stops with `needs_spec_change`) | the build passes or attempts run out |
| `timing_setup` FAIL by more than a quarter of the period | stops: `needs_spec_change` (pipeline the RTL or slow the clock) | at once |
| `timing_setup` FAIL, closer | resizer setup margin, then `SYNTH_STRATEGY` `DELAY 1`, then `DELAY 3` | after three steps: `needs_rtl_change` |
| `timing_hold` FAIL | resizer hold margin 0.15 ns, then 0.3 ns | after two steps: `needs_review` |
| `routing`, `drc` or `antenna` FAIL | antenna repair iterations, then a global-route adjustment, then (if allowed) a bigger die | `needs_review` |
| toolchain, configuration, or another flow error | stops: `needs_review` with the error codes | at once |

Exit code: 0 when it ends with every required check passing, otherwise the best attempt's code. It prints the diff
of the best attempt against the original; copy the change in yourself if you want it. The rules cover the LibreLane
target; for `scl_c1d` they only stop with the right handoff.

## `chipflow mcp`: let an AI client drive it

A [Model Context Protocol](https://modelcontextprotocol.io) server over stdio. Point an MCP client at it:

```bash
chipflow mcp --root . --log agent-runs/mcp-log.jsonl
```

For example, in a client that takes a command line, register the command `chipflow mcp --root /path/to/repo`
with `CHIPFLOW_TOOLCHAIN` set in its environment (the Docker image and `env.sh` already set it).

| Tool | Does |
|---|---|
| `list_projects`, `describe_project` | find projects; show target, files and the specification |
| `build` | run `chipflow build`; return exit code, failed checks with messages, timing per corner, size, tool error codes |
| `report`, `read_file` | the full report; any evidence file or source under the root |
| `new_attempt`, `write_file`, `diff` | copy a project, change `chip.toml`, `pads.toml`, `rtl/*` (and `tb/*` only with `--allow-spec-changes`), see the change |
| `suggest` | what the rule policy would do next, or why it would stop |
| `spec_questions`, `check_spec`, `create_project`, `finish_project` | the guided flow for a new chip ([AI agents](ai-agents.md)) |
| `agent_loop` | run the rule-based fix loop on a project |

It also offers the prompt `design_chip`. Setup for each app: [AI agents](ai-agents.md).

Guards the server enforces, whatever the client asks: reads stay under `--root`; writes go only to attempts this
server made, or to `rtl/` and `tb/` of a draft made by `create_project`; a write that changes the specification or
a testbench of an attempt is undone and refused; the only command it runs is `chipflow build`.

## The run log

Both write JSON Lines, one record per step (`chipflow.agent.log/1`): `session` (project, settings, specification, file hashes),
`attempt` (who chose the change, the rule and its reason, the edits, the diff, and the result summary: exit code,
failed checks, timing per corner, size, tool error codes), `decision` (next action or stop, with the reason), `tool`
(each MCP call) and `end`. Records hold diffs and summaries, never PDK data or run trees, so logs can be shared.
Each attempt record pairs a state (the previous result and the implementation settings) with an action (the change)
and its outcome; `chipflow dataset export` turns that into training data ([fine-tuning data](dataset.md)).

## Results (19 December 2026, cloud Linux, the Part 5 toolchain)

| Case | Agent run | Outcome |
|---|---|---|
| pwm-ihp on a 40 × 40 µm die (`PDN-0185`: no room for the power straps) | `--allow-floorplan`: 40 → 50 µm (still `PDN-0185`) → 62.5 µm | `done` on attempt 3, exit 0, all 24 required checks |
| the same without `--allow-floorplan` | one attempt | `needs_spec_change`, naming `PDN-0185` |
| counter-ihp at 0.8 ns | one attempt (setup slack −8.47 ns against 0.8 ns) | `needs_spec_change` |
| pwm-ihp with the planted duty bug | one attempt (`rtl_tests` 0 of 4) | `needs_rtl_change` |
| a scripted MCP client over stdio on the 40 µm PWM | build (exit 2, `PDN-0185`), `suggest`, a clock change refused, a 65 µm die accepted, build | exit 0; 12 log records |

No AI model was called for any of this. The MCP server was exercised with a scripted client that speaks the stdio
transport; a specific AI application has not been tried with it here.

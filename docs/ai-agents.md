# Using ChipAuto from AI agents

ChipAuto works with any agent: through its MCP server, which most agents speak, or through the CLI, where every
command an agent needs prints JSON. Nothing here is tied to one vendor, and ChipAuto itself calls no model.

| How | Works with | What the agent gets |
|---|---|---|
| `chipauto mcp` (stdio) | Claude Code, Codex CLI, Cursor, OpenCode, Gemini CLI, VS Code Copilot and other MCP clients | 14 tools and the `design_chip` prompt, with guards enforced by the server |
| CLI with `--json` | any agent that can run shell commands | the same steps; [AGENTS.md](../AGENTS.md) tells it how |
| `chipauto agent --model-url` | a local model behind an OpenAI-compatible server | the fix loop decided by your model instead of the rules |

## The guided flow: describe a chip, answer questions, get a build

1. **Interview.** `spec_questions` (or `chipauto spec questions --json`) gives the questions to ask: what the chip
   does, which target, inputs and outputs with widths, clock, reset, the behaviours the tests must prove, an area
   limit and names, with the limits of each target.
2. **Spec.** The agent writes the answers as `spec.toml` (format `chipauto.spec/1`) and checks it with
   `check_spec`, which names every problem: bad names, widths, a pin budget the frame cannot meet, no behaviours.
3. **Project.** `create_project` writes a draft: `chip.toml` derived from the spec, an
   RTL skeleton with the exact ports, a testbench with one failing check per behaviour, and an `AGENTS.md`.
4. **Design.** The agent writes the RTL and completes the checks. In a draft, `write_file` may change `rtl/` and
   `tb/` in place, and nothing else: the clock, ports and behaviours change only through `spec.toml`, so the agent
   cannot quietly weaken what the person asked for.
5. **Build and fix.** `build` returns the failed checks; the agent fixes and builds again. For timing or floorplan
   failures, `agent_loop` runs ChipAuto's tuning rules in copies.
6. **Finish.** After a passing build, the person reads the testbench and `finish_project` ends the draft.

```bash
chipauto spec questions --json
chipauto spec check spec.toml --json
chipauto spec create spec.toml chips/pwm --json
chipauto build chips/pwm/chip.toml --json
chipauto report chips/pwm --format json
chipauto agent chips/pwm --json --allow-floorplan
```

`build --json` sends the flow's progress to stderr and prints one JSON summary on stdout: exit code, failed checks
with messages, timing per corner, size and tool error codes.

## Connecting an MCP client

The server needs the toolchain: install it ([install](install.md)) and set `CHIPAUTO_TOOLCHAIN`, or pass
`--toolchain`. `--root` is the only folder it reads or writes. The snippets follow each app's documented format;
check your app's docs if it has changed.

**Claude Code**

```bash
claude mcp add chipauto -- chipauto mcp --root .
```

**Codex CLI** (`~/.codex/config.toml`)

```toml
[mcp_servers.chipauto]
command = "chipauto"
args = ["mcp", "--root", "/path/to/your/chips"]
env = { CHIPAUTO_TOOLCHAIN = "/path/to/toolchain.toml" }
```

**Cursor** (`.cursor/mcp.json`), **Gemini CLI** (`.gemini/settings.json`) and **Claude Desktop** use the same shape:

```json
{"mcpServers": {"chipauto": {"command": "chipauto", "args": ["mcp", "--root", "."],
                             "env": {"CHIPAUTO_TOOLCHAIN": "/path/to/toolchain.toml"}}}}
```

**OpenCode** (`opencode.json`)

```json
{"$schema": "https://opencode.ai/config.json",
 "mcp": {"chipauto": {"type": "local", "command": ["chipauto", "mcp", "--root", "."], "enabled": true,
                      "environment": {"CHIPAUTO_TOOLCHAIN": "/path/to/toolchain.toml"}}}}
```

**VS Code (Copilot agent mode)** (`.vscode/mcp.json`)

```json
{"servers": {"chipauto": {"type": "stdio", "command": "chipauto", "args": ["mcp", "--root", "."]}}}
```

Clients that support MCP prompts (Claude Code, Gemini CLI and others) show `design_chip` as a command; the others
reach the same steps through `spec_questions` and the server's instructions.

## Running the fix loop with your own model

A fine-tuned ChipAuto model (see [fine-tuning data](dataset.md)) plugs into `chipauto agent`. Serve it with any
OpenAI-compatible server (Ollama, vLLM, llama.cpp's server, LM Studio), then:

```bash
chipauto agent chips/pwm --model-url http://localhost:11434/v1 --model chipauto-qwen --allow-floorplan
```

The model gets exactly the training format (same system message and state). ChipAuto checks every answer and
uses the rules instead when the reply is not one valid JSON answer, edits anything outside the implementation,
grows the die without `--allow-floorplan`, repeats a change already tried, or says `done` while a check fails.
Each fallback is logged, and those logs feed the next round of training data. A key for a hosted endpoint is read
from `CHIPAUTO_MODEL_API_KEY`, never from the command line.

## What was tested (19 December 2026)

A scripted MCP client played the agent with fixed answers on the open IHP PDK: interview, a spec with two planted
mistakes (both named by `check_spec`), `create_project`, a build of the skeleton (exit 2, `rtl_tests` 0 of 4), a
one-module PWM written through `write_file`, a build with exit 0 and every required check passing,
`finish_project`, and `agent_loop`. No model was called. The client is in `scripts/guided-demo/` to run again. The first runs found two checker bugs: clock tree
synthesis added a dummy load cell to the one-module PWM, and `flow_constraints` and `timing_coverage` treated its
unconnected output as missing parasitics. Both are fixed.

The model hook ran against a stand-in OpenAI-compatible server (not a model) on a PWM with a 40 µm die: the
first build stopped at `PDN-0185`, the stand-in answered with a 70 µm die, and the second build passed with exit
0. `build --json` on `counter-ihp` printed one JSON summary (exit 0) with the flow's progress on stderr. The client configs above were not run inside those apps
here.

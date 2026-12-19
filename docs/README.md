# Documentation

## Using chipflow

| Page | For |
|---|---|
| [Quickstart](quickstart.md) | install, build the counter, start and build your own design |
| [Installing the open toolchain](install.md) | Docker or one script; what is pinned and how |
| [New projects and reports](new-project.md) | `chipflow init` and `chipflow report` in full |
| [LibreLane target](librelane-target.md) | the open-PDK target: project format, checks, results, limits |
| [Shared signoff checks](signoff-checks.md) | parasitics, static timing, SDF and simulation, for every target |
| [SCL target](scl-target.md) | the SCL C1D 1.2 µm target and the S8 reference chip |
| [Result contract](result-contract.md) | check states, evidence rules and exit codes |
| [AI agents](ai-agents.md) | The guided flow (describe, answer questions, build) for any agent: MCP setup for each app, CLI JSON, your own model |
| [Agents](agent.md) | `chipflow agent` and the `chipflow mcp` server, their guards and the run log |
| [Fine-tuning data](dataset.md) | `chipflow dataset export` and `score`, the seed set and a LoRA recipe |
| [Acceptance projects](acceptance.md) | counter and PWM on both targets, and the planted defects |
| [CI](ci.md) | what runs on every push |

## Extending chipflow

| Page | For |
|---|---|
| [Adding a target](adding-a-target.md) | bring another PDK or flow, with the rules every target keeps |
| [Stage contracts](stage-contracts.md) | the SCL stage contracts (milestone 1) |
| [Project format](project-format.md) and [validation contract](m2-validation-contract.md) | the SCL `chip.toml` schema |

## History and evidence (SCL milestones, November 2026)

These record how the SCL target was built and qualified. They describe the state at the time they were written and
are kept unchanged as evidence; for the current state, use the pages above and
[implementation status](implementation-status.md).

- [Milestone 1](milestone-1.md), [environment](m1-environment.md), [workarounds](m1-workarounds.md),
  [reference inventory](reference-inventory.md)
- [Milestone 2](milestone-2.md), [progress](milestone-2-progress.md), [verification](milestone-2-verification.md),
  [handoff](milestone-2-handoff.md)
- [Milestone 3](milestone-3.md), [verification](milestone-3-verification.md)
- [Milestone 4](milestone-4.md), [S8 downstream verification](s8-downstream-verification.md)
- [Getting started (SCL, WSL)](getting-started.md), [supported configurations](supported-configurations.md),
  [known limitations](known-limitations.md)

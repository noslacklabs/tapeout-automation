# Fine-tuning data from agent runs

`chipflow dataset export` turns the run logs that `chipflow agent` writes ([agents](agent.md)) into training data
for a LoRA fine-tune of a small open-weight model (7-8B, for example Qwen2.5-Coder-7B-Instruct or Qwen3-8B), and
`chipflow dataset score` measures a trained model against it. Nothing here calls a model, rents a GPU or uploads
anything.

```bash
python3 scripts/seed_runs.py --out seed --jobs 2              # agent runs on planted problems (open PDK only)
chipflow dataset export seed/logs/*.jsonl --out seed/dataset
chipflow dataset score seed/dataset/val.jsonl --predictions predictions.jsonl
```

## What one example is

One decision. The model gets the specification, the changes already tried in the session and the newest build
result, and answers with one JSON object: a change to the implementation or a reason to stop.

```json
{"messages": [
  {"role": "system", "content": "You are the implementation agent for chipflow ... Reply with exactly one JSON object ..."},
  {"role": "user", "content": "{\"attempt\": 1, \"specification\": {\"clock\": {\"period_ns\": 9.0, ...}, ...},
                               \"implementation\": {...}, \"earlier_changes\": [], \"result\": {\"exit_code\": 1,
                               \"failed\": [{\"check\": \"timing_setup\", ...}], \"timing_ns\": [...]}}"},
  {"role": "assistant", "content": "{\"action\": \"setup-margin\", \"edits\": {\"librelane.PL_RESIZER_SETUP_SLACK_MARGIN\": 0.412, ...}, \"reason\": \"...\"}"}
 ],
 "metadata": {"id": "...", "kind": "action", "session": "...", "session_outcome": "done", "verified": true,
              "next_progress": "same", "label_source": "rules", "target": "librelane", ...}}
```

Answers are either `{"action", "edits", "reason"}`, where every edit key is `floorplan.*` or `librelane.*`, or
`{"stop", "reason"}` with `done`, `needs_rtl_change`, `needs_spec_change`, `needs_review` or `out_of_rules`. The
rows are the conversational format that TRL's `SFTTrainer` and LLaMA-Factory (`sharegpt` with role tags) read
directly, with the base model's own chat template. The export also writes `dataset_info.json` for LLaMA-Factory
and `manifest.json` (counts, answers, what was skipped and why, hashes of the source logs).

## What gets in

| Kept by default | Left out by default |
|---|---|
| every decision of a session that ended with every check passing | changes made in sessions that never passed (`--include-unverified` keeps them, marked `verified: false`) |
| every stop, with the evidence it names | anything from the SCL target (`--include-private` keeps it, for private use only, and warns) |
| summaries of the result: failed checks, slack per corner, size, tool error codes | absolute paths, run folders, file contents and full logs |

Every example is checked before it is written: the three roles in order, valid JSON, a known stop or an edit that
stays in the implementation, and no absolute path anywhere, metadata included. Identical examples are written
once. Whole sessions go to one side of the train/validation split, so a path is never split between them.

## The seed set: `datasets/seed-v1`

Made with `scripts/seed_runs.py`: 14 copies of `counter-ihp` and `pwm-ihp` on the open IHP PDK with planted
problems (die too small with and without `--allow-floorplan`, clocks at 0.8, 8.6, 9.0, 9.4 and 9.8 ns, three RTL
bugs, one clean copy), each run through `chipflow agent` on chipflow 0.2.0.dev2.

| | |
|---|---|
| examples | 24 (14 train, 10 validation), 10 changes and 14 stops |
| answers | done 8, die growth 8, needs_rtl_change 4, needs_spec_change 2, setup margin 1, delay synthesis 1 |
| size | about 2,000 to 3,000 characters per example (roughly 600 to 900 tokens) |
| left out | 3 changes from the 8.6 ns session, which never passed |

The first pass of these runs found a real bug: a 9.4 ns clock failed `timing_coverage` because OpenSTA reads the
period back as 9.400001. It is fixed, and the set was made after the fix.

**Limits.** This is a seed to prove the pipeline, not enough to train on (see seed-v2 below): a useful LoRA needs hundreds to thousands
of decisions, from more designs and more kinds of failure (hold, routing, antenna and congestion are not in it yet).
The labels are the rule policy's choices, so a model trained only on them can at best match the rules; it learns
something new only from sessions where people or other agents made the changes. The dataset is under the
repository's Apache-2.0 licence.

## The larger set: `datasets/seed-v2`

seed-v1's runs plus 101 sessions on eight more public designs in `scripts/seed-designs` (UART transmitter, LFSR,
8x8 multiplier, ALU, four-entry FIFO, CRC-8, popcount, multiply-accumulate), each a `spec.toml` with RTL and a
self-checking testbench that passes every required check on IHP. `scripts/seed_runs.py --set designs` makes each
variant through the guided flow and plants one problem: die too small (45% and 60% of the baseline side with
`--allow-floorplan`, 55% without, 75% to land just above), clocks at 60%, 88%, 95% and 110% of the baseline path,
large clock uncertainty with zero input hold delay, 92% placement density, two RTL bugs, and a clean copy. Run on
chipflow 0.2.0.dev3 and later, 19 December 2026.

| | |
|---|---|
| examples | 184 (144 train, 40 validation), 69 changes and 115 stops; 209 with `--include-unverified` |
| answers | done 64, die growth 63, needs_rtl_change 25, needs_spec_change 20, needs_review 6, setup margin 4, delay synthesis 2 |
| designs | 18 to 21 examples each for the eight new designs, 13 counter, 11 PWM |
| left out | 25 changes from sessions that never passed (setup ladders that did not close, hold repair) |

What the runs showed, which the data now carries:

- **Die size** is the rule that works best: every too-small die passed after one to four 25% growth steps.
- **Setup tuning rarely closes.** Of 12 timing sessions that needed tuning, 4 passed. The others are limited by the
  4 ns I/O delays the starter constraints write, which no resizer margin or synthesis strategy can shorten, so the
  rules spend three builds before handing off with `needs_rtl_change`.
- **Hold**: zero input hold delay with 0.9 ns uncertainty made the hold repair run out of room (`RSZ-0060`,
  `DPL-0038`); the rules stop with `needs_review` or `needs_spec_change`. No hold rule closed a design.
- **Routing and antenna rules never fired**: these designs route cleanly even at 92% density (which instead stops
  placement, `DPL-0038` or `GPL-0301`, and grows the die).

The first builds of these designs also found a chipflow bug, fixed before the runs: OpenSTA writes SDF
conditions Icarus rejects, so gate-level timing simulation failed on seven of the eight designs.

**Limits.** Still small for a LoRA, and lopsided: die growth and stops make up most of it, while setup, hold and
routing changes are rare or absent, because the designs are small and the rules rarely succeed there. The labels
remain the rule policy's choices. It is enough to check that a fine-tuned model learns the format and the easy
decisions; teaching better decisions than the rules needs sessions where people or a stronger model made the
changes, which `chipflow agent --model-url` now logs in the same format.

## Training recipe (not run yet)

Two equivalent recipes, both for one 24 GB GPU with 4-bit QLoRA. Neither has been run: there is no GPU here, and
the base model weights come from Hugging Face, which needs a download on the training machine.

- LLaMA-Factory: `training/llamafactory-qwen2.5-coder-7b-lora.yaml` (reads `datasets/seed-v2` through its
  `dataset_info.json`; for Qwen3-8B change the model and set `template: qwen3`).
- TRL: `training/train_trl.py` trains on the answer only (prompt/completion split), saves the adapter under
  `training/out/`, and writes greedy replies on the validation split to `training/out/predictions.jsonl`.

LoRA rank 16, alpha 32, dropout 0.05 on all linear layers, learning rate 1e-4 with cosine decay, 3 epochs and an
effective batch of 16 are starting points, not tuned values. For Qwen3, turn thinking off when generating
(`enable_thinking=False` in the chat template), because the answers carry no reasoning block.

## Scoring a model

`chipflow dataset score` reads JSONL rows of `{"id": <metadata.id>, "output": <the model's reply>}` and reports:

| Field | Meaning |
|---|---|
| `valid` | share of replies that are one well-formed answer and change nothing outside the implementation |
| `decision` | share with the same stop outcome, or the same action, as the label |
| `exact` | the same decision and, for changes, the same edits |
| `by_kind` | `decision` for changes and stops separately |

Because the labels come from the rules, this measures agreement with the rules. Whether a model's change makes the
build pass is a separate test: apply its edits to an attempt copy and build it, which `chipflow mcp` already allows.

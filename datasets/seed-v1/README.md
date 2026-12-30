# ChipAuto agent seed dataset, v1

24 decisions (14 train, 10 validation) from `chipauto agent` runs on planted problems in the public `counter-ihp`
and `pwm-ihp` designs, on the open IHP SG13G2 PDK. Format `chipauto.dataset/1`: chat rows
(`system`/`user`/`assistant`) for TRL or LLaMA-Factory (`dataset_info.json` included). How it was made, what is in
it and its limits: [docs/dataset.md](../../docs/dataset.md).

- No SCL data, no absolute paths, no file contents. Labels come from the rule policy (`label_source: rules`).
- Too small to train a useful model; it proves the pipeline.
- The runs were logged before the tool was renamed from chipflow. The rows use the new name; the hashes in
  `manifest.json` are of the original logs.
- Licensed under Apache-2.0, like the rest of the repository ([LICENSE](../../LICENSE)).

Rebuild:

```bash
python3 scripts/seed_runs.py --out seed --jobs 2
chipauto dataset export seed/logs/*.jsonl --out datasets/seed-v1
```

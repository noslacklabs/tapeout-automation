# ChipAuto agent dataset, seed-v2

184 decisions (144 train, 40 validation) from `chipauto agent` runs on planted problems in ten public designs
(counter, PWM and the eight in `scripts/seed-designs`) on the open IHP SG13G2 PDK. Format `chipauto.dataset/1`:
chat rows for TRL or LLaMA-Factory (`dataset_info.json` included). How it was made, what is in it and what the
runs showed: [docs/dataset.md](../../docs/dataset.md#the-larger-set-datasetsseed-v2).

- No SCL data, no absolute paths, no file contents. Labels come from the rule policy (`label_source: rules`).
- Lopsided toward die growth and stops; setup, hold and routing changes are rare or absent.
- The runs were logged before the tool was renamed from chipflow. The rows use the new name; the hashes in
  `manifest.json` are of the original logs.
- Licensed under Apache-2.0, like the rest of the repository ([LICENSE](../../LICENSE)).

Rebuild (several hours on four cores):

```bash
python3 scripts/seed_runs.py --out seed --jobs 2
python3 scripts/seed_runs.py --set designs --out seed --jobs 4 --prune
chipauto dataset export seed/logs/*.jsonl --out datasets/seed-v2
```

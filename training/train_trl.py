"""LoRA fine-tune on the chipflow agent dataset with TRL, then write replies for `chipflow dataset score`.

NOT RUN YET. Needs a CUDA GPU (about 24 GB with --four-bit for a 7-8B model) and
    pip install "torch" "transformers>=4.51" "trl>=0.19" "peft>=0.15" "datasets" "bitsandbytes"
Nothing is uploaded: the adapter and predictions are written to --out only.

    python training/train_trl.py --data datasets/seed-v2 --base Qwen/Qwen2.5-Coder-7B-Instruct --four-bit
    chipflow dataset score datasets/seed-v2/val.jsonl --predictions training/out/predictions.jsonl
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path


def to_prompt_completion(row: dict) -> dict:
    # The loss is taken on the answer only: the prompt is the system message and the build state.
    return {"prompt": row["messages"][:-1], "completion": row["messages"][-1:]}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--data", type=Path, required=True, help="folder written by chipflow dataset export")
    parser.add_argument("--base", default="Qwen/Qwen2.5-Coder-7B-Instruct", help="or Qwen/Qwen3-8B")
    parser.add_argument("--out", type=Path, default=Path("training/out"))
    parser.add_argument("--epochs", type=float, default=3.0)
    parser.add_argument("--four-bit", action="store_true", help="QLoRA: load the base model in 4-bit")
    args = parser.parse_args()

    import torch
    from datasets import load_dataset
    from peft import LoraConfig
    from transformers import AutoModelForCausalLM, AutoTokenizer, BitsAndBytesConfig
    from trl import SFTConfig, SFTTrainer

    files = {"train": str(args.data / "train.jsonl"), "validation": str(args.data / "val.jsonl")}
    raw = load_dataset("json", data_files=files)
    data = raw.map(to_prompt_completion, remove_columns=raw["train"].column_names)

    tokenizer = AutoTokenizer.from_pretrained(args.base)
    quant = BitsAndBytesConfig(load_in_4bit=True, bnb_4bit_quant_type="nf4",
                               bnb_4bit_compute_dtype=torch.bfloat16) if args.four_bit else None
    model = AutoModelForCausalLM.from_pretrained(args.base, torch_dtype=torch.bfloat16,
                                                 quantization_config=quant, device_map="auto")
    lora = LoraConfig(r=16, lora_alpha=32, lora_dropout=0.05, target_modules="all-linear", task_type="CAUSAL_LM")
    config = SFTConfig(output_dir=str(args.out / "adapter"), num_train_epochs=args.epochs,
                       per_device_train_batch_size=2, gradient_accumulation_steps=8, learning_rate=1e-4,
                       lr_scheduler_type="cosine", warmup_ratio=0.1, bf16=True, logging_steps=5,
                       eval_strategy="epoch", save_strategy="epoch", max_length=4096, report_to="none")
    trainer = SFTTrainer(model=model, args=config, train_dataset=data["train"], eval_dataset=data["validation"],
                         processing_class=tokenizer, peft_config=lora)
    trainer.train()
    trainer.save_model(str(args.out / "adapter"))

    # Greedy replies on the validation split, in the form `chipflow dataset score` reads.
    model = trainer.model.eval()
    with (args.out / "predictions.jsonl").open("w", encoding="utf-8") as handle:
        for row in raw["validation"]:
            prompt = tokenizer.apply_chat_template(row["messages"][:-1], tokenize=False, add_generation_prompt=True)
            inputs = tokenizer(prompt, return_tensors="pt").to(model.device)
            with torch.no_grad():
                out = model.generate(**inputs, max_new_tokens=256, do_sample=False)
            text = tokenizer.decode(out[0][inputs["input_ids"].shape[1]:], skip_special_tokens=True)
            handle.write(json.dumps({"id": row["metadata"]["id"], "output": text}) + "\n")


if __name__ == "__main__":
    main()

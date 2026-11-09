"""LoRA fine-tuning of a local chat model on data from scripts/export_finetune.py.

Pipeline template: it has not been run on real data yet (there is none in this repo). Loss is
computed on the assistant answer only. The result is a LoRA adapter (or, with --merge, a full model)
that can be served by vLLM / Ollama and plugged in through LLM_BASE_URL / LLM_MODEL without code
changes, then evaluated with the existing scripts (eval_hard_cases.py etc.; the export already
leaves every evaluation order out of the training data).

Safety switch: by default the script refuses to train when the data comes from synthetic orders or
rule-simulated reviews; --allow-synthetic overrides it for pipeline tests only.

Install (separate environment, needs a CUDA GPU; ~16-24 GB VRAM for a 7B model, less with --load-4bit):
  pip install -r requirements-finetune.txt

Usage:
  python scripts/train_lora.py --data data/finetune --dry-run                 # check data, no torch needed
  python scripts/train_lora.py --data data/finetune --base Qwen/Qwen2.5-7B-Instruct --out runs/lora-v1
  python scripts/train_lora.py ... --tasks order_analysis --load-4bit --merge
"""
import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from core.finetune import check_sample  # noqa: E402


def load(path: Path, tasks) -> list[dict]:
    if not path.exists():
        return []
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    return [r for r in rows if not tasks or r["meta"]["task"] in tasks]


def inspect(train: list[dict], val: list[dict]) -> dict:
    """Format problems and synthetic share; used by --dry-run and as the pre-flight check."""
    problems = [(i, p) for i, s in enumerate(train + val) for p in check_sample(s)]
    allrows = train + val
    synthetic = sum(bool(s["meta"].get("synthetic_order")) or bool(s["meta"].get("simulated")) for s in allrows)
    chars = [sum(len(m["content"]) for m in s["messages"]) for s in allrows]
    by_task = {}
    for s in allrows:
        by_task[s["meta"]["task"]] = by_task.get(s["meta"]["task"], 0) + 1
    return {"train": len(train), "val": len(val), "by_task": by_task, "synthetic_or_simulated": synthetic,
            "max_chars": max(chars, default=0), "mean_chars": round(sum(chars) / len(chars)) if chars else 0,
            "problems": problems[:20]}


def tokenize(tok, sample: dict, max_len: int):
    """input_ids + labels with the prompt (system + user) masked out (-100)."""
    msgs = sample["messages"]
    prompt = tok.apply_chat_template(msgs[:2], tokenize=True, add_generation_prompt=True)
    full = tok.apply_chat_template(msgs, tokenize=True, add_generation_prompt=False)
    if full[:len(prompt)] != prompt:  # chat template not prefix-stable: fall back to answer-only text
        answer = tok(msgs[2]["content"] + (tok.eos_token or ""), add_special_tokens=False)["input_ids"]
        full = prompt + answer
    if len(full) > max_len:
        return None
    return {"input_ids": full, "attention_mask": [1] * len(full),
            "labels": [-100] * len(prompt) + full[len(prompt):]}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--data", default=str(ROOT / "data/finetune"))
    ap.add_argument("--base", default="Qwen/Qwen2.5-7B-Instruct", help="HF model id or local path")
    ap.add_argument("--out", default=str(ROOT / "runs/lora"))
    ap.add_argument("--tasks", nargs="*", choices=["order_analysis", "push_review"])
    ap.add_argument("--epochs", type=float, default=2)
    ap.add_argument("--lr", type=float, default=2e-4)
    ap.add_argument("--batch", type=int, default=2)
    ap.add_argument("--grad-accum", type=int, default=8)
    ap.add_argument("--max-len", type=int, default=4096, help="order_analysis prompts carry the full tag vocabulary")
    ap.add_argument("--lora-r", type=int, default=16)
    ap.add_argument("--lora-alpha", type=int, default=32)
    ap.add_argument("--lora-dropout", type=float, default=0.05)
    ap.add_argument("--load-4bit", action="store_true", help="QLoRA (needs bitsandbytes)")
    ap.add_argument("--merge", action="store_true", help="also save adapter merged into the base model")
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--allow-synthetic", action="store_true", help="train on synthetic / simulated data (pipeline test only)")
    ap.add_argument("--dry-run", action="store_true", help="only check the data")
    args = ap.parse_args()

    data = Path(args.data)
    train, val = load(data / "train.jsonl", args.tasks), load(data / "val.jsonl", args.tasks)
    info = inspect(train, val)
    print(json.dumps(info, ensure_ascii=False, indent=2))
    if info["problems"]:
        sys.exit("data has format problems; fix the export first")
    if not train:
        sys.exit(f"no training samples in {data}; run scripts/export_finetune.py first")
    if info["synthetic_or_simulated"] and not args.allow_synthetic:
        sys.exit(f"{info['synthetic_or_simulated']} samples come from synthetic orders or simulated reviews; "
                 "a model trained on them proves nothing. Use real (desensitized) reviewed orders, "
                 "or pass --allow-synthetic to test the pipeline only.")
    if args.dry_run:
        print("dry run: data OK")
        return

    import torch
    from peft import LoraConfig, get_peft_model, prepare_model_for_kbit_training
    from transformers import (AutoModelForCausalLM, AutoTokenizer, DataCollatorForSeq2Seq, Trainer,
                              TrainingArguments, set_seed)

    set_seed(args.seed)
    tok = AutoTokenizer.from_pretrained(args.base, trust_remote_code=True)
    if tok.pad_token is None:
        tok.pad_token = tok.eos_token
    dtype = torch.bfloat16 if torch.cuda.is_available() and torch.cuda.is_bf16_supported() else torch.float16
    kwargs = {"torch_dtype": dtype, "device_map": "auto", "trust_remote_code": True}
    if args.load_4bit:
        from transformers import BitsAndBytesConfig
        kwargs["quantization_config"] = BitsAndBytesConfig(load_in_4bit=True, bnb_4bit_quant_type="nf4",
                                                           bnb_4bit_compute_dtype=dtype, bnb_4bit_use_double_quant=True)
    model = AutoModelForCausalLM.from_pretrained(args.base, **kwargs)
    if args.load_4bit:
        model = prepare_model_for_kbit_training(model)
    model = get_peft_model(model, LoraConfig(
        r=args.lora_r, lora_alpha=args.lora_alpha, lora_dropout=args.lora_dropout, task_type="CAUSAL_LM",
        target_modules=["q_proj", "k_proj", "v_proj", "o_proj", "gate_proj", "up_proj", "down_proj"]))
    model.print_trainable_parameters()

    def encode(rows):
        out = [t for t in (tokenize(tok, r, args.max_len) for r in rows) if t]
        if len(out) < len(rows):
            print(f"skipped {len(rows) - len(out)} samples longer than --max-len {args.max_len}")
        return out

    train_ds, val_ds = encode(train), encode(val)
    out = Path(args.out)
    trainer = Trainer(
        model=model, train_dataset=train_ds, eval_dataset=val_ds or None,
        data_collator=DataCollatorForSeq2Seq(tok, padding=True, label_pad_token_id=-100),
        args=TrainingArguments(
            output_dir=str(out), num_train_epochs=args.epochs, learning_rate=args.lr, lr_scheduler_type="cosine",
            warmup_ratio=0.05, per_device_train_batch_size=args.batch, per_device_eval_batch_size=args.batch,
            gradient_accumulation_steps=args.grad_accum, gradient_checkpointing=True, logging_steps=10,
            eval_strategy="epoch" if val_ds else "no", save_strategy="epoch", save_total_limit=2,
            bf16=dtype == torch.bfloat16, fp16=dtype == torch.float16, report_to=[], seed=args.seed,
            remove_unused_columns=False))
    trainer.train()
    model.save_pretrained(out / "adapter")
    tok.save_pretrained(out / "adapter")
    meta = {"base": args.base, "data": str(data), "manifest": json.loads((data / "manifest.json").read_text(encoding="utf-8"))
            if (data / "manifest.json").exists() else None, "args": vars(args), "info": info,
            "metrics": trainer.state.log_history[-5:]}
    (out / "train_meta.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    if args.merge:
        if args.load_4bit:
            print("--merge with --load-4bit: reload the base in 16-bit and merge the adapter separately")
        else:
            model.merge_and_unload().save_pretrained(out / "merged", safe_serialization=True)
            tok.save_pretrained(out / "merged")
    print(f"done: {out}")


if __name__ == "__main__":
    main()

"""QLoRA fine-tune of the explanation LLM (Kaggle T4 GPU, ~20-40 min for 3k examples).

    python -m ml.finetune.train_llm --data data/finetune/llm --out /kaggle/working/llm-run \
        --base Qwen/Qwen3-4B-Instruct-2507 --epochs 2
    python -m ml.finetune.train_llm --merge --base Qwen/Qwen3-4B-Instruct-2507 \
        --adapter /kaggle/working/llm-run/adapter --merged /tmp/sentinel-qwen3-4b

* the prompt is rendered with the model's own chat template (`add_generation_prompt=True`), which is
  exactly what llama.cpp `--jinja` renders at serving time; loss is computed on the answer tokens only
* LoRA r=16 on all attention/MLP projections; fp16 (T4 has no bf16). Default on Kaggle: fp16 base
  (`--no-4bit`, 8 GB fits a 16 GB T4); 4-bit NF4 QLoRA is available where bitsandbytes training works
* `--no-4bit --cpu` runs the same code on a tiny model for a local smoke test
"""

from __future__ import annotations

import argparse
import json
import time
from pathlib import Path
from typing import Any

TARGETS = ["q_proj", "k_proj", "v_proj", "o_proj", "gate_proj", "up_proj", "down_proj"]


def load_jsonl(path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def prompt_text(tok: Any, messages: list[dict[str, str]]) -> str:
    kw: dict[str, Any] = {"tokenize": False, "add_generation_prompt": True}
    try:  # hybrid Qwen3 templates: same non-thinking switch the API sends to llama.cpp
        return tok.apply_chat_template(messages, enable_thinking=False, **kw)
    except TypeError:
        return tok.apply_chat_template(messages, **kw)


def encode(tok: Any, ex: dict[str, Any], max_len: int) -> dict[str, list[int]]:
    msgs = ex["messages"]
    end = tok.eos_token or "<|im_end|>"
    p_ids = tok(prompt_text(tok, msgs[:2]), add_special_tokens=False)["input_ids"]
    a_ids = tok(msgs[2]["content"] + end, add_special_tokens=False)["input_ids"]
    ids = (p_ids + a_ids)[:max_len]
    labels = ([-100] * len(p_ids) + a_ids)[:max_len]
    return {"input_ids": ids, "attention_mask": [1] * len(ids), "labels": labels}


def train(a: argparse.Namespace) -> dict[str, Any]:
    import torch
    from datasets import Dataset
    from peft import LoraConfig, get_peft_model, prepare_model_for_kbit_training
    from transformers import (
        AutoModelForCausalLM,
        AutoTokenizer,
        DataCollatorForSeq2Seq,
        Trainer,
        TrainingArguments,
    )

    cuda = torch.cuda.is_available() and not a.cpu
    tok = AutoTokenizer.from_pretrained(a.base)
    if tok.pad_token is None:
        tok.pad_token = tok.eos_token
    data = Path(a.data)
    tr = [encode(tok, e, a.max_len) for e in load_jsonl(data / "train.jsonl")[: a.limit or None]]
    va = [encode(tok, e, a.max_len) for e in load_jsonl(data / "val.jsonl")[:200]]
    lens = sorted(len(x["input_ids"]) for x in tr)
    print(f"train={len(tr)} val={len(va)} tokens p50={lens[len(lens) // 2]} max={lens[-1]}")

    kw: dict[str, Any] = {"torch_dtype": torch.float16 if cuda else torch.float32}
    if cuda:
        kw["device_map"] = {"": 0}
        if a.no_4bit and torch.cuda.device_count() > 1:
            # fp16 4B (8 GB) + training does not fit one 15 GB T4: split the layers over both GPUs
            # (GPU 0 keeps headroom for the logits / loss over the 151k-token vocabulary)
            n = torch.cuda.device_count()
            kw["device_map"] = "auto"
            kw["max_memory"] = {0: "7GiB", **{i: "13GiB" for i in range(1, n)}}
    if cuda and not a.no_4bit:
        from transformers import BitsAndBytesConfig

        kw["quantization_config"] = BitsAndBytesConfig(
            load_in_4bit=True,
            bnb_4bit_quant_type="nf4",
            bnb_4bit_compute_dtype=torch.float16,
            bnb_4bit_use_double_quant=True,
        )
    model = AutoModelForCausalLM.from_pretrained(a.base, **kw)
    if "quantization_config" in kw:
        model = prepare_model_for_kbit_training(model, use_gradient_checkpointing=True)
    elif cuda:
        model.gradient_checkpointing_enable()
        model.enable_input_require_grads()
    present = {n.split(".")[-1] for n, _ in model.named_modules()}
    model = get_peft_model(
        model,
        LoraConfig(
            r=a.lora_r,
            lora_alpha=2 * a.lora_r,
            lora_dropout=0.05,
            target_modules=[t for t in TARGETS if t in present],
            task_type="CAUSAL_LM",
        ),
    )
    if "quantization_config" not in kw:
        # fp16 base + fp16 AMP: trainable (LoRA) weights must be fp32 for the gradient scaler
        for prm in model.parameters():
            if prm.requires_grad:
                prm.data = prm.data.float()
    model.print_trainable_parameters()
    out = Path(a.out)
    args = TrainingArguments(
        output_dir=str(out / "ckpt"),
        num_train_epochs=a.epochs,
        max_steps=a.max_steps or -1,
        per_device_train_batch_size=a.batch,
        per_device_eval_batch_size=a.batch,
        gradient_accumulation_steps=a.grad_accum,
        learning_rate=a.lr,
        lr_scheduler_type="cosine",
        warmup_ratio=0.05,
        weight_decay=0.0,
        logging_steps=10,
        eval_strategy="steps",
        eval_steps=a.eval_steps,
        save_strategy="no",
        fp16=cuda,
        gradient_checkpointing=cuda,
        report_to="none",
        remove_unused_columns=False,
        seed=a.seed,
        dataloader_num_workers=0,
        use_cpu=not cuda,
    )
    trainer = Trainer(
        model=model,
        args=args,
        train_dataset=Dataset.from_list(tr),
        eval_dataset=Dataset.from_list(va),
        data_collator=DataCollatorForSeq2Seq(tok, padding=True, label_pad_token_id=-100),
    )
    t0 = time.time()
    res = trainer.train()
    ev = trainer.evaluate()
    model.save_pretrained(out / "adapter")
    tok.save_pretrained(out / "adapter")
    rep = {
        "base": a.base,
        "examples": len(tr),
        "epochs": a.epochs,
        "lora_r": a.lora_r,
        "quantized_base": "quantization_config" in kw,
        "train_loss": round(float(res.training_loss), 4),
        "eval_loss": round(float(ev["eval_loss"]), 4),
        "minutes": round((time.time() - t0) / 60, 1),
        "log": [h for h in trainer.state.log_history if "loss" in h or "eval_loss" in h],
    }
    (out / "train_report.json").write_text(json.dumps(rep, indent=2))
    print(json.dumps({k: v for k, v in rep.items() if k != "log"}, indent=2))
    return rep


def merge(base: str, adapter: str, merged: str) -> None:
    """fp16 base + LoRA -> plain HF checkpoint (input for llama.cpp convert_hf_to_gguf.py)."""
    import torch
    from peft import PeftModel
    from transformers import AutoModelForCausalLM, AutoTokenizer

    m = AutoModelForCausalLM.from_pretrained(base, torch_dtype=torch.float16, low_cpu_mem_usage=True)
    m = PeftModel.from_pretrained(m, adapter).merge_and_unload()
    m.save_pretrained(merged, safe_serialization=True)
    AutoTokenizer.from_pretrained(adapter).save_pretrained(merged)
    print(f"merged model written to {merged}")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--data", default="data/finetune/llm")
    ap.add_argument("--out", default="artifacts/finetune/llm-run")
    ap.add_argument("--base", default="Qwen/Qwen3-4B-Instruct-2507")
    ap.add_argument("--epochs", type=float, default=2)
    ap.add_argument("--max-steps", type=int, default=0)
    ap.add_argument("--batch", type=int, default=4)
    ap.add_argument("--grad-accum", type=int, default=4)
    ap.add_argument("--lr", type=float, default=2e-4)
    ap.add_argument("--lora-r", type=int, default=16)
    ap.add_argument("--max-len", type=int, default=768)
    ap.add_argument("--eval-steps", type=int, default=50)
    ap.add_argument("--limit", type=int, default=0, help="use only the first N training examples")
    ap.add_argument("--seed", type=int, default=7)
    ap.add_argument("--no-4bit", action="store_true")
    ap.add_argument("--cpu", action="store_true")
    ap.add_argument("--merge", action="store_true")
    ap.add_argument("--adapter", default=None)
    ap.add_argument("--merged", default=None)
    a = ap.parse_args()
    if a.merge:
        merge(
            a.base,
            a.adapter or str(Path(a.out) / "adapter"),
            a.merged or str(Path(a.out) / "merged"),
        )
    else:
        train(a)


if __name__ == "__main__":
    main()

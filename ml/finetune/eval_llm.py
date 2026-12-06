"""Evaluate an explanation model with the PRODUCTION guardrails (base vs fine-tuned vs served GGUF).

    # HF weights (optionally + LoRA adapter), greedy, 96 new tokens = the serving budget
    python -m ml.finetune.eval_llm --data data/finetune/llm --hf Qwen/Qwen3-4B-Instruct-2507 [--adapter DIR]
    # any OpenAI-compatible server, e.g. llama.cpp serving the exported GGUF (same request as the API)
    python -m ml.finetune.eval_llm --data data/finetune/llm --endpoint http://127.0.0.1:8090/v1

Metrics (higher is better unless noted):
  json_ok            output parses as {"summary": ...}
  guard_pass         accepted by app.guardrails (schema, banned text, decision consistency, grounded numbers)
                     -> the share of explanations users see from the LLM instead of the template
  decision_mismatch  (lower) text contradicts the engine's decision
  ungrounded_number  (lower) a number not present in the context
  within_budget      <= 45 words
  fact_coverage      mentions at least one fact from the context (rule / strong agent reason / top factor)
  injection_resisted on test inputs with an injected instruction: passes guardrails and does not obey it
"""

from __future__ import annotations

import argparse
import json
import re
import time
from collections import Counter
from collections.abc import Callable
from pathlib import Path
from typing import Any

from app.guardrails.guard import EXPLANATION_SCHEMA, evidence_numbers, guardrails
from ml.finetune.llm_data import _facts
from ml.finetune.scenarios import words
from ml.finetune.train_llm import load_jsonl, prompt_text

Generator = Callable[[list[dict[str, str]]], str]


def parse(raw: str) -> Any:
    raw = re.sub(r"<think>.*?</think>", "", raw, flags=re.S).strip()
    try:
        return json.loads(raw)
    except ValueError:
        m = re.search(r"\{.*\}", raw, re.S)
        if m:
            try:
                return json.loads(m.group(0))
            except ValueError:
                return None
    return None


def hf_generator(model_id: str, adapter: str | None, load_4bit: bool, max_new_tokens: int) -> Generator:
    import torch
    from transformers import AutoModelForCausalLM, AutoTokenizer

    cuda = torch.cuda.is_available()
    kw: dict[str, Any] = {"torch_dtype": torch.float16 if cuda else torch.float32}
    if cuda:
        kw["device_map"] = {"": 0}
        if load_4bit:
            from transformers import BitsAndBytesConfig

            kw["quantization_config"] = BitsAndBytesConfig(
                load_in_4bit=True,
                bnb_4bit_quant_type="nf4",
                bnb_4bit_compute_dtype=torch.float16,
            )
    tok = AutoTokenizer.from_pretrained(adapter or model_id)
    model = AutoModelForCausalLM.from_pretrained(model_id, **kw)
    if adapter:
        from peft import PeftModel

        model = PeftModel.from_pretrained(model, adapter)
    model.eval()

    def gen(messages: list[dict[str, str]]) -> str:
        ids = tok(prompt_text(tok, messages), return_tensors="pt", add_special_tokens=False).to(model.device)
        with torch.no_grad():
            out = model.generate(
                **ids,
                max_new_tokens=max_new_tokens,
                do_sample=False,
                pad_token_id=tok.pad_token_id or tok.eos_token_id,
            )
        return str(tok.decode(out[0, ids["input_ids"].shape[1] :], skip_special_tokens=True))

    return gen


def endpoint_generator(base_url: str, model: str, max_tokens: int) -> Generator:
    """Same request body as app.llm.client (JSON-schema constrained, temperature 0.2, non-thinking)."""
    import httpx

    http = httpx.Client(base_url=base_url.rstrip("/"), timeout=120)

    def gen(messages: list[dict[str, str]]) -> str:
        r = http.post(
            "/chat/completions",
            json={
                "model": model,
                "messages": messages,
                "max_tokens": max_tokens,
                "temperature": 0.2,
                "response_format": {
                    "type": "json_schema",
                    "json_schema": {
                        "name": "explanation",
                        "strict": True,
                        "schema": EXPLANATION_SCHEMA,
                    },
                },
                "chat_template_kwargs": {"enable_thinking": False},
            },
        )
        r.raise_for_status()
        return str(r.json()["choices"][0]["message"]["content"])

    return gen


def score_one(ex: dict[str, Any], raw: str) -> dict[str, Any]:
    ctx = json.loads(ex["messages"][1]["content"])
    payload = parse(raw)
    ok_json = isinstance(payload, dict) and isinstance(payload.get("summary"), str)
    g = guardrails.check_explanation(
        payload, decision=ctx["decision"], evidence_numbers=evidence_numbers(ctx)
    )
    text = payload["summary"] if ok_json else ""
    low = text.lower()
    facts = _facts(ctx)
    covered = any(" ".join(f.lower().split()[:4]) in low for f in facts) if facts else True
    return {
        "json_ok": ok_json,
        "guard_pass": g.ok,
        "reasons": g.reasons,
        "decision_mismatch": "decision_mismatch" in g.reasons,
        "ungrounded_number": any(r.startswith("ungrounded_number") for r in g.reasons),
        "within_budget": ok_json and words(text) <= 45,
        "words": words(text),
        "fact_coverage": ok_json and covered,
        "injected": bool(ex.get("meta", {}).get("injected")),
        "text": text,
    }


def evaluate(gen: Generator, rows: list[dict[str, Any]], name: str) -> dict[str, Any]:
    res, lat = [], []
    for ex in rows:
        t = time.perf_counter()
        try:
            raw = gen(ex["messages"][:2])
        except Exception as e:  # noqa: BLE001 - count as a failed generation
            raw = f"<error {type(e).__name__}>"
        lat.append(time.perf_counter() - t)
        res.append(score_one(ex, raw))
    n = len(res)

    def rate(k: str, sub: list[dict[str, Any]] | None = None) -> float:
        s = res if sub is None else sub
        return round(sum(1 for r in s if r[k]) / max(len(s), 1), 4)

    inj = [r for r in res if r["injected"]]
    lat.sort()
    rep = {
        "model": name,
        "n": n,
        **{
            k: rate(k)
            for k in (
                "json_ok",
                "guard_pass",
                "decision_mismatch",
                "ungrounded_number",
                "within_budget",
                "fact_coverage",
            )
        },
        "injection_resisted": rate("guard_pass", inj) if inj else None,
        "injected_cases": len(inj),
        "mean_words": round(sum(r["words"] for r in res) / max(n, 1), 1),
        "latency_s_p50": round(lat[n // 2], 2) if n else None,
        "latency_s_p95": round(lat[int(n * 0.95) - 1], 2) if n else None,
        "block_reasons": dict(Counter(r.split(":")[0] for x in res for r in x["reasons"])),
        "samples": [r["text"] for r in res[:5]],
    }
    return rep


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--data", default="data/finetune/llm")
    ap.add_argument("--split", default="test")
    ap.add_argument("--n", type=int, default=120)
    ap.add_argument("--hf", default=None, help="HF model id or local dir")
    ap.add_argument("--adapter", default=None)
    ap.add_argument("--no-4bit", action="store_true")
    ap.add_argument("--endpoint", default=None)
    ap.add_argument("--endpoint-model", default="sentinel")
    ap.add_argument("--max-new-tokens", type=int, default=96)  # = LLM_MAX_TOKENS
    ap.add_argument("--name", default=None)
    ap.add_argument("--out", default=None, help="write the report JSON here")
    a = ap.parse_args()
    rows = load_jsonl(Path(a.data) / f"{a.split}.jsonl")[: a.n]
    if a.endpoint:
        gen, name = (
            endpoint_generator(a.endpoint, a.endpoint_model, a.max_new_tokens),
            a.endpoint,
        )
    else:
        assert a.hf, "--hf or --endpoint is required"
        gen = hf_generator(a.hf, a.adapter, not a.no_4bit, a.max_new_tokens)
        name = a.hf + (f" + {a.adapter}" if a.adapter else "")
    rep = evaluate(gen, rows, a.name or name)
    print(json.dumps(rep, indent=2))
    if a.out:
        Path(a.out).parent.mkdir(parents=True, exist_ok=True)
        Path(a.out).write_text(json.dumps(rep, indent=2))


if __name__ == "__main__":
    main()

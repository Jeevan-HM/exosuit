"""Generate and score structured intents without applying any proposed edits."""

from __future__ import annotations

import argparse
import json
from collections import defaultdict
from pathlib import Path
from typing import Any

from exosuit_intent import (
    BASE_MODEL,
    DEVICE_CHOICES,
    DTYPE_CHOICES,
    decision_key,
    read_records,
    resolve_device,
    resolve_dtype,
    validate_plan,
)

METRICS = ("json_valid", "contract_valid", "decision_correct")


def score_answer(text: str, expected: dict[str, Any], context: dict[str, Any]) -> dict[str, Any]:
    """Score a model response for JSON validity, contract compliance, and exact decision."""
    try:
        actual = json.loads(text)
    except (ValueError, TypeError):
        return {"json_valid": False, "contract_valid": False, "decision_correct": False, "error": "Invalid JSON"}
    try:
        validate_plan(actual, context)
    except (ValueError, TypeError, KeyError) as error:
        return {"json_valid": True, "contract_valid": False, "decision_correct": False, "error": str(error)}
    return {
        "json_valid": True,
        "contract_valid": True,
        "decision_correct": decision_key(actual) == decision_key(expected),
        "error": None,
    }


def load_eval_model(
    model_id: str, revision: str, adapter: Path | None, device: str, torch_dtype: Any
) -> tuple[Any, Any, str, str]:
    """Load the base model (and optional LoRA adapter) onto `device`."""
    from peft import PeftConfig, PeftModel
    from transformers import AutoModelForCausalLM, AutoTokenizer

    if adapter:
        cfg = PeftConfig.from_pretrained(adapter)
        model_id = cfg.base_model_name_or_path
        revision = cfg.revision or revision

    tokenizer_kwargs = {} if adapter else {"revision": revision}
    tokenizer = AutoTokenizer.from_pretrained(adapter or model_id, **tokenizer_kwargs, trust_remote_code=False)
    model = AutoModelForCausalLM.from_pretrained(
        model_id,
        revision=revision,
        dtype=torch_dtype,
        attn_implementation="sdpa",
        trust_remote_code=False,
        use_safetensors=True,
    )
    if adapter:
        model = PeftModel.from_pretrained(model, adapter)
    model.to(device).eval()
    model.config.use_cache = True
    return model, tokenizer, model_id, revision


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--model", default=BASE_MODEL)
    parser.add_argument("--revision", default="main")
    parser.add_argument("--adapter", type=Path)
    parser.add_argument("--device", default="auto", choices=DEVICE_CHOICES)
    parser.add_argument("--dtype", default="auto", choices=DTYPE_CHOICES)
    parser.add_argument("--limit", type=int)
    parser.add_argument("--max-new-tokens", type=int, default=256)
    args = parser.parse_args()

    if args.output.exists() or args.output.with_suffix(".summary.json").exists():
        parser.error("Choose a new output path; evaluation results will not be overwritten.")
    if not 1 <= args.max_new_tokens <= 1024:
        parser.error("max-new-tokens must be between 1 and 1024.")

    records = read_records(args.data)
    if args.limit is not None:
        if args.limit < 1:
            parser.error("limit must be positive.")
        records = records[: args.limit]

    import torch

    device = resolve_device(args.device)
    torch_dtype, dtype_label = resolve_dtype(device, args.dtype)

    model, tokenizer, model_id, revision = load_eval_model(
        args.model, args.revision, args.adapter, device, torch_dtype
    )
    stops = {tokenizer.eos_token_id}
    if "<|end|>" in tokenizer.get_vocab():
        stops.add(tokenizer.convert_tokens_to_ids("<|end|>"))
    eos_token_ids = sorted(s for s in stops if s is not None)
    pad_token_id = tokenizer.pad_token_id or tokenizer.eos_token_id
    context_limit = getattr(model.config, "max_position_embeddings", 4096)

    totals: dict[str, int] = defaultdict(int)
    by_kind: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    args.output.parent.mkdir(parents=True, exist_ok=True)

    with args.output.open("w", encoding="utf-8") as handle:
        for row in records:
            expected = json.loads(row["messages"][-1]["content"])
            validate_plan(expected, row["context"])

            inputs = tokenizer.apply_chat_template(
                row["messages"][:-1], tokenize=True, add_generation_prompt=True, return_dict=True, return_tensors="pt"
            ).to(device)
            prompt_len = inputs["input_ids"].shape[-1]
            if prompt_len + args.max_new_tokens > context_limit:
                raise ValueError(f"{row['id']}: prompt plus requested answer exceeds the model context.")

            with torch.inference_mode():
                ids = model.generate(
                    **inputs,
                    max_new_tokens=args.max_new_tokens,
                    do_sample=False,
                    eos_token_id=eos_token_ids,
                    pad_token_id=pad_token_id,
                )
            text = tokenizer.decode(ids[0, prompt_len:], skip_special_tokens=True).strip()
            score = score_answer(text, expected, row["context"])

            kind = row.get("kind", "manual")
            output = {
                "id": row["id"],
                "kind": kind,
                "synthetic": row.get("synthetic"),
                "request": row["messages"][-2]["content"],
                "expected": expected,
                "response": text,
                "score": score,
            }
            handle.write(json.dumps(output) + "\n")
            handle.flush()

            totals["examples"] += 1
            by_kind[kind]["examples"] += 1
            for metric in METRICS:
                totals[metric] += int(score[metric])
                by_kind[kind][metric] += int(score[metric])
            print(f"{totals['examples']}/{len(records)} {row['id']}: decision_correct={score['decision_correct']}")

    summary = {
        "base_model": model_id,
        "revision": getattr(model.config, "_commit_hash", None) or revision,
        "adapter": str(args.adapter) if args.adapter else None,
        "device": device,
        "dtype": dtype_label,
        "counts": dict(totals),
        "rates": {k: totals[k] / totals["examples"] for k in METRICS},
        "by_kind": {key: dict(value) for key, value in by_kind.items()},
        "limitations": (
            "Exact structured decision score, ignoring explanation/question wording. "
            "Synthetic sets measure only this generator's software tasks. Review the "
            "clinical intent and clarification wording separately. No hardware or "
            "patient validation."
        ),
    }
    args.output.with_suffix(".summary.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()

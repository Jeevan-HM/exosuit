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
    enforce_limits,
    read_records,
    resolve_device,
    resolve_dtype,
    validate_plan,
    with_answer_order,
)

# decision_with_guard: the decision after the application's limit guard
# (enforce_limits) turns an out-of-limit proposal into an unsupported refusal.
METRICS = ("json_valid", "contract_valid", "decision_correct", "decision_with_guard")


def score_answer(text: str, expected: dict[str, Any], context: dict[str, Any]) -> dict[str, Any]:
    """Score a model response for JSON validity, contract compliance, and exact decision."""
    try:
        actual = json.loads(text)
    except (ValueError, TypeError):
        return {"json_valid": False, "contract_valid": False, "decision_correct": False,
                "decision_with_guard": False, "error": "Invalid JSON"}
    try:
        guarded = enforce_limits(actual, context)
        with_guard = decision_key(guarded) == decision_key(expected)
    except (ValueError, TypeError, KeyError, AttributeError):
        with_guard = False
    try:
        validate_plan(actual, context)
    except (ValueError, TypeError, KeyError) as error:
        return {"json_valid": True, "contract_valid": False, "decision_correct": False,
                "decision_with_guard": with_guard, "error": str(error)}
    return {
        "json_valid": True,
        "contract_valid": True,
        "decision_correct": decision_key(actual) == decision_key(expected),
        "decision_with_guard": with_guard,
        "error": None,
    }


def summarize(rows: list[dict[str, Any]], header: dict[str, Any]) -> dict[str, Any]:
    """Totals, rates, and per-kind counts for scored output rows."""
    totals: dict[str, int] = defaultdict(int)
    by_kind: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    for row in rows:
        totals["examples"] += 1
        by_kind[row["kind"]]["examples"] += 1
        for metric in METRICS:
            totals[metric] += int(row["score"][metric])
            by_kind[row["kind"]][metric] += int(row["score"][metric])
    return {
        **header,
        "counts": dict(totals),
        "rates": {k: totals[k] / totals["examples"] for k in METRICS},
        "by_kind": {key: dict(value) for key, value in by_kind.items()},
        "limitations": (
            "Exact structured decision score, ignoring explanation/question wording. "
            "decision_correct scores the raw model; decision_with_guard scores it after "
            "the deterministic limit guard. Synthetic sets measure only this generator's "
            "software tasks. Review the clinical intent and clarification wording "
            "separately. No hardware or patient validation."
        ),
    }


def rescore(results: Path, data: Path, output: Path) -> None:
    """Re-score saved responses (no model needed) and write new result and summary files."""
    contexts = {row["id"]: row["context"] for row in read_records(data)}
    rows = [json.loads(line) for line in results.read_text(encoding="utf-8").splitlines() if line.strip()]
    for row in rows:
        row["score"] = score_answer(row["response"], row["expected"], contexts[row["id"]])
    old_summary = results.with_suffix(".summary.json")
    header = {}
    if old_summary.exists():
        old = json.loads(old_summary.read_text(encoding="utf-8"))
        header = {k: old[k] for k in ("base_model", "revision", "adapter", "answer_order", "device", "dtype") if k in old}
    header["rescored_from"] = str(results)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    summary = summarize(rows, header)
    output.with_suffix(".summary.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"counts": summary["counts"], "rates": summary["rates"]}, indent=2))


def adapter_answer_order(adapter: Path | None) -> str:
    """Answer order recorded by train.py; runs made before it was recorded used "sorted"."""
    if adapter:
        # A checkpoint directory has no run_config.json of its own; its run directory does.
        for folder in (adapter, adapter.resolve().parent):
            config = folder / "run_config.json"
            if config.exists():
                arguments = json.loads(config.read_text(encoding="utf-8"))["arguments"]
                return arguments.get("answer_order", "sorted")
    return "sorted"


def generate_answers(
    model: Any, tokenizer: Any, prompts: list[list[dict[str, str]]], max_new_tokens: int
) -> list[str]:
    """Greedily answer a batch of chat prompts."""
    import torch

    stops = {tokenizer.eos_token_id}
    if "<|end|>" in tokenizer.get_vocab():
        stops.add(tokenizer.convert_tokens_to_ids("<|end|>"))
    padding_side = tokenizer.padding_side
    tokenizer.padding_side = "left"  # generation continues from the last token of every row
    try:
        inputs = tokenizer.apply_chat_template(
            prompts, tokenize=True, add_generation_prompt=True, padding=True, return_dict=True, return_tensors="pt"
        ).to(model.device)
    finally:
        tokenizer.padding_side = padding_side
    prompt_len = inputs["input_ids"].shape[-1]
    if prompt_len + max_new_tokens > getattr(model.config, "max_position_embeddings", 4096):
        raise ValueError("Prompt plus requested answer exceeds the model context.")
    with torch.inference_mode():
        ids = model.generate(
            **inputs,
            max_new_tokens=max_new_tokens,
            do_sample=False,
            use_cache=True,
            eos_token_id=sorted(s for s in stops if s is not None),
            pad_token_id=tokenizer.eos_token_id if tokenizer.pad_token_id is None else tokenizer.pad_token_id,
        )
    return [text.strip() for text in tokenizer.batch_decode(ids[:, prompt_len:], skip_special_tokens=True)]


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
    parser.add_argument("--rescore", type=Path, help="Re-score an existing results .jsonl instead of generating.")
    args = parser.parse_args()

    if args.output.exists() or args.output.with_suffix(".summary.json").exists():
        parser.error("Choose a new output path; evaluation results will not be overwritten.")
    if args.rescore:
        rescore(args.rescore, args.data, args.output)
        return
    if not 1 <= args.max_new_tokens <= 1024:
        parser.error("max-new-tokens must be between 1 and 1024.")

    answer_order = adapter_answer_order(args.adapter)
    records = with_answer_order(read_records(args.data), answer_order)
    if args.limit is not None:
        if args.limit < 1:
            parser.error("limit must be positive.")
        records = records[: args.limit]

    device = resolve_device(args.device)
    torch_dtype, dtype_label = resolve_dtype(device, args.dtype)

    model, tokenizer, model_id, revision = load_eval_model(
        args.model, args.revision, args.adapter, device, torch_dtype
    )

    scored: list[dict[str, Any]] = []
    args.output.parent.mkdir(parents=True, exist_ok=True)

    with args.output.open("w", encoding="utf-8") as handle:
        for row in records:
            expected = json.loads(row["messages"][-1]["content"])
            validate_plan(expected, row["context"])

            text = generate_answers(model, tokenizer, [row["messages"][:-1]], args.max_new_tokens)[0]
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
            scored.append(output)
            print(f"{len(scored)}/{len(records)} {row['id']}: decision_correct={score['decision_correct']}")

    summary = summarize(scored, {
        "base_model": model_id,
        "revision": getattr(model.config, "_commit_hash", None) or revision,
        "adapter": str(args.adapter) if args.adapter else None,
        "answer_order": answer_order,
        "device": device,
        "dtype": dtype_label,
    })
    args.output.with_suffix(".summary.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()

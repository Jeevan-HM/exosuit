"""LoRA fine-tuning (CUDA, Apple Silicon MPS, or CPU) for exosuit intent proposals."""

from __future__ import annotations

import argparse
import importlib.metadata
import json
import os
import platform
from pathlib import Path
from typing import Any

os.environ.setdefault("HF_HUB_DISABLE_TELEMETRY", "1")

from evaluate import generate_answers, score_answer
from exosuit_intent import (
    ANSWER_ORDERS,
    BASE_MODEL,
    DEVICE_CHOICES,
    DTYPE_CHOICES,
    EncodedDataset,
    assert_disjoint,
    empty_device_cache,
    read_records,
    resolve_device,
    resolve_dtype,
    sha256,
    synchronize_device,
    validate_plan,
    with_answer_order,
)

HERE = Path(__file__).resolve().parent
TRACKED_PACKAGES = (
    "torch",
    "transformers",
    "peft",
    "accelerate",
    "tokenizers",
    "huggingface-hub",
    "safetensors",
)


SELECTION_METRICS = ("decision_with_guard", "decision_correct", "loss")


def decision_trainer(records: list[dict[str, Any]], max_new_tokens: int = 256, **trainer_kwargs: Any) -> Any:
    """Build a Trainer whose evaluation also answers `records` and reports decision accuracy.

    The scores are added in `evaluation_loop`, before metrics reach the log, early
    stopping, and best-checkpoint selection.
    """
    from transformers import Trainer

    class DecisionTrainer(Trainer):
        def evaluation_loop(self, dataloader, description, *args, metric_key_prefix="eval", **kwargs):
            output = super().evaluation_loop(
                dataloader, description, *args, metric_key_prefix=metric_key_prefix, **kwargs
            )
            self.model.eval()
            size = self.args.per_device_eval_batch_size
            correct = {"decision_correct": 0, "decision_with_guard": 0}
            for start in range(0, len(records), size):
                batch = records[start : start + size]
                prompts = [row["messages"][:-1] for row in batch]
                answers = generate_answers(self.model, self.processing_class, prompts, max_new_tokens)
                for row, answer in zip(batch, answers, strict=True):
                    score = score_answer(answer, json.loads(row["messages"][-1]["content"]), row["context"])
                    for name in correct:
                        correct[name] += int(score[name])
            for name, count in correct.items():
                output.metrics[f"{metric_key_prefix}_{name}"] = count / len(records)
            return output

    return DecisionTrainer(**trainer_kwargs)


def preflight(requested_device: str = "auto", requested_dtype: str = "auto") -> dict[str, Any]:
    """Verify selected compute device and forward/backward + SDPA execution."""
    import torch

    device = resolve_device(requested_device)
    torch_dtype, dtype_label = resolve_dtype(device, requested_dtype)

    # Exercise both forward and backward kernels instead of only checking a name.
    x = torch.randn(128, 128, device=device, dtype=torch_dtype, requires_grad=True)
    loss = (x @ x.T).float().square().mean()
    loss.backward()

    attention = torch.randn(1, 4, 32, 32, device=device, dtype=torch_dtype, requires_grad=True)
    attention_loss = (
        torch.nn.functional.scaled_dot_product_attention(attention, attention, attention)
        .float()
        .square()
        .mean()
    )
    attention_loss.backward()
    synchronize_device(device)

    if (
        not torch.isfinite(loss)
        or not torch.isfinite(x.grad).all()
        or not torch.isfinite(attention_loss)
        or not torch.isfinite(attention.grad).all()
    ):
        raise RuntimeError(f"{device.upper()} {dtype_label} forward/backward check was not finite.")

    result: dict[str, Any] = {
        "device": device,
        "dtype": dtype_label,
        "torch": torch.__version__,
        "forward_backward": "passed",
        "sdpa_forward_backward": "passed",
    }
    if device == "cuda":
        result.update(
            {
                "cuda_runtime": torch.version.cuda,
                "gpu": torch.cuda.get_device_name(),
                "capability": list(torch.cuda.get_device_capability()),
                "vram_gib": round(torch.cuda.get_device_properties(0).total_memory / 1024**3, 1),
                "bf16_forward_backward": "passed" if dtype_label == "bf16" else "skipped",
            }
        )
    elif device == "mps":
        result.update({"arch": platform.machine(), "macos": platform.mac_ver()[0]})
        try:
            ram_bytes = os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES")
            result["unified_memory_gib"] = round(ram_bytes / 1024**3, 1)
        except (AttributeError, OSError, ValueError):
            pass
    else:
        result["arch"] = platform.machine()

    del x, loss, attention, attention_loss
    empty_device_cache(device)
    return result


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data", type=Path, default=HERE / "intent_data_v2")
    parser.add_argument("--output", type=Path, default=HERE / "runs" / "intent-pilot")
    parser.add_argument("--model", default=BASE_MODEL)
    parser.add_argument("--revision", default="main")
    parser.add_argument("--device", default="auto", choices=DEVICE_CHOICES)
    parser.add_argument("--dtype", default="auto", choices=DTYPE_CHOICES)
    parser.add_argument("--epochs", type=float, default=2.0)
    parser.add_argument("--learning-rate", type=float, default=1e-4)
    parser.add_argument("--rank", type=int, default=16)
    parser.add_argument("--batch-size", type=int, default=2)
    parser.add_argument("--gradient-accumulation", type=int, default=8)
    parser.add_argument("--max-length", type=int, default=2048)
    parser.add_argument("--max-steps", type=int, default=-1)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument(
        "--answer-order", default="status-first", choices=ANSWER_ORDERS,
        help="Key order of the answers the model learns to write; evaluate.py reads it from the run.",
    )
    parser.add_argument(
        "--select-by", default="decision_with_guard", choices=SELECTION_METRICS,
        help="Validation metric that picks the best checkpoint and drives early stopping.",
    )
    parser.add_argument("--preflight-only", action="store_true")
    parser.add_argument("--validate-only", action="store_true")
    args = parser.parse_args()

    if args.preflight_only:
        return args

    if (
        args.batch_size < 1
        or args.gradient_accumulation < 1
        or args.rank < 1
        or args.epochs <= 0
        or args.learning_rate <= 0
    ):
        parser.error("Batch size, gradient accumulation, rank, epochs, and learning rate must be positive.")
    if not 128 <= args.max_length <= 4096:
        parser.error("Use a max length between 128 and 4096 tokens.")
    if not args.validate_only and args.output.exists() and any(args.output.iterdir()):
        parser.error("Output directory is not empty. Pick a new --output for this experiment.")
    return args


def main() -> None:
    args = parse_args()
    if args.preflight_only:
        print(json.dumps(preflight(args.device, args.dtype), indent=2))
        return

    from transformers import (
        AutoTokenizer,
        DataCollatorForSeq2Seq,
        EarlyStoppingCallback,
        TrainingArguments,
        set_seed,
    )

    set_seed(args.seed)
    splits = {
        name: with_answer_order(read_records(args.data / f"{name}.jsonl"), args.answer_order)
        for name in ("train", "validation", "test")
    }
    assert_disjoint(splits)
    for rows in splits.values():
        for row in rows:
            validate_plan(json.loads(row["messages"][-1]["content"]), row["context"])

    tokenizer = AutoTokenizer.from_pretrained(args.model, revision=args.revision, trust_remote_code=False)
    if tokenizer.pad_token_id is None:
        tokenizer.pad_token = tokenizer.eos_token
    tokenizer.padding_side = "right"

    datasets = {name: EncodedDataset(tokenizer, rows, args.max_length) for name, rows in splits.items()}
    summary = {
        name: {"examples": len(ds), "max_tokens": max(len(r["input_ids"]) for r in ds.rows)}
        for name, ds in datasets.items()
    }
    print(json.dumps(summary, indent=2))
    if args.validate_only:
        print("Dataset isolation, proposal labels, chat format, lengths, and answer masks passed. No model weights were loaded.")
        return

    hardware = preflight(args.device, args.dtype)
    device = hardware["device"]
    dtype_label = hardware["dtype"]
    torch_dtype, _ = resolve_dtype(device, dtype_label)

    from peft import LoraConfig, TaskType, get_peft_model
    from transformers import AutoModelForCausalLM

    model = AutoModelForCausalLM.from_pretrained(
        args.model,
        revision=args.revision,
        dtype=torch_dtype,
        attn_implementation="sdpa",
        trust_remote_code=False,
        use_safetensors=True,
        low_cpu_mem_usage=True,
    )
    resolved_revision = getattr(model.config, "_commit_hash", None) or args.revision
    model.config.use_cache = False
    model = get_peft_model(
        model,
        LoraConfig(
            r=args.rank,
            lora_alpha=args.rank * 2,
            lora_dropout=0.05,
            target_modules="all-linear",
            bias="none",
            task_type=TaskType.CAUSAL_LM,
            revision=resolved_revision,
        ),
    )
    model.print_trainable_parameters()

    args.output.mkdir(parents=True, exist_ok=True)
    run = {
        "purpose": "Therapist intent-to-proposal pilot; no live hardware execution.",
        "base_model": args.model,
        "resolved_revision": resolved_revision,
        "arguments": {k: str(v) if isinstance(v, Path) else v for k, v in vars(args).items()},
        "hardware": hardware,
        "datasets": summary,
        "data_sha256": {name: sha256(args.data / f"{name}.jsonl") for name in splits},
        "versions": {name: importlib.metadata.version(name) for name in TRACKED_PACKAGES},
    }
    (args.output / "run_config.json").write_text(json.dumps(run, indent=2) + "\n", encoding="utf-8")
    (args.output / "data_manifest.json").write_text(
        (args.data / "manifest.json").read_text(encoding="utf-8"), encoding="utf-8"
    )

    trainer = decision_trainer(
        records=splits["validation"],
        model=model,
        args=TrainingArguments(
            output_dir=str(args.output),
            num_train_epochs=args.epochs,
            max_steps=args.max_steps,
            learning_rate=args.learning_rate,
            per_device_train_batch_size=args.batch_size,
            per_device_eval_batch_size=args.batch_size,
            gradient_accumulation_steps=args.gradient_accumulation,
            use_cpu=(device == "cpu"),
            bf16=(device == "cuda" and dtype_label == "bf16"),
            fp16=(device == "cuda" and dtype_label == "fp16"),
            optim="adamw_torch",
            adam_epsilon=1e-4 if (device == "mps" and dtype_label == "fp16") else 1e-8,
            weight_decay=0.01,
            warmup_ratio=0.05,
            max_grad_norm=1.0,
            gradient_checkpointing=True,
            gradient_checkpointing_kwargs={"use_reentrant": False},
            eval_strategy="epoch",
            save_strategy="epoch",
            save_total_limit=2,
            load_best_model_at_end=True,
            metric_for_best_model=args.select_by,
            greater_is_better=(args.select_by != "loss"),
            prediction_loss_only=True,
            logging_steps=10,
            report_to="none",
            push_to_hub=False,
            seed=args.seed,
            data_seed=args.seed,
            dataloader_num_workers=0,
            dataloader_pin_memory=(device == "cuda"),
        ),
        train_dataset=datasets["train"],
        eval_dataset=datasets["validation"],
        data_collator=DataCollatorForSeq2Seq(tokenizer, padding=True, label_pad_token_id=-100, pad_to_multiple_of=8),
        processing_class=tokenizer,
        callbacks=[EarlyStoppingCallback(early_stopping_patience=2)],
    )
    trainer.train()

    print(f"Best checkpoint by {args.select_by}: {trainer.state.best_model_checkpoint} ({trainer.state.best_metric:.4f})")

    # Training selects on validation only. Test generation is an explicit later step.
    final = args.output / "adapter"
    trainer.save_model(str(final))
    tokenizer.save_pretrained(final)
    (final / "run_config.json").write_text(json.dumps(run, indent=2) + "\n", encoding="utf-8")
    print(f"Saved adapter and tokenizer to {final}. Evaluate intent correctness; validation loss is not clinical validation.")


if __name__ == "__main__":
    main()

"""Merge a LoRA adapter into its base model so llama.cpp can convert it to GGUF.

Run this on the Mac or the training PC, not on the Jetson.
"""

from __future__ import annotations

import argparse
from pathlib import Path


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--adapter", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if args.output.exists():
        parser.error("Choose a new output folder; nothing will be overwritten.")

    import torch
    from peft import PeftConfig, PeftModel
    from transformers import AutoModelForCausalLM, AutoTokenizer

    config = PeftConfig.from_pretrained(args.adapter)
    model = AutoModelForCausalLM.from_pretrained(
        config.base_model_name_or_path,
        revision=config.revision,
        dtype=torch.bfloat16,
        trust_remote_code=False,
        use_safetensors=True,
    )
    merged = PeftModel.from_pretrained(model, args.adapter).merge_and_unload(safe_merge=True)
    merged.save_pretrained(args.output, safe_serialization=True)
    AutoTokenizer.from_pretrained(args.adapter, trust_remote_code=False).save_pretrained(args.output)
    print(f"Merged model written to {args.output}")


if __name__ == "__main__":
    main()

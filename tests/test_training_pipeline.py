"""Integration tests for Phi-4-mini tokenization, answer masking, and LoRA training."""

import json
import random
import tempfile
import unittest
from unittest import mock

from build_intent_data import demo_context
from evaluate import generate_answers
from exosuit_intent import (
    BASE_MODEL,
    EncodedDataset,
    encode_answer,
    messages_for,
    proposal,
    resolve_device,
    resolve_dtype,
)
from train import decision_trainer, preflight


class TokenAndTrainingTests(unittest.TestCase):
    def tokenizer(self):
        from transformers import AutoTokenizer

        return AutoTokenizer.from_pretrained(BASE_MODEL, trust_remote_code=False, local_files_only=True)

    def row(self):
        context = demo_context(random.Random(1), "tokens", 1)
        request = "Increase extension pressure by 1 psi."
        target = context["parameters"]["extension_pressure"]["value"] + 1
        change = {"parameter": "extension_pressure", "value": target, "unit": "psi"}
        answer = proposal(context, "propose_update", [change])
        return {
            "id": "tokens",
            "context": context,
            "messages": messages_for(request, context)
            + [{"role": "assistant", "content": json.dumps(answer)}],
        }

    def test_real_phi4_answer_mask_and_length_failure(self):
        tok = self.tokenizer()
        row = self.row()
        encoded = encode_answer(tok, row, 2048)
        supervised = [value for value in encoded["labels"] if value != -100]
        text = tok.decode(supervised, skip_special_tokens=True)
        self.assertEqual(json.loads(text), json.loads(row["messages"][-1]["content"]))
        self.assertGreater(encoded["labels"].count(-100), 20)
        with self.assertRaises(ValueError):
            encode_answer(tok, row, 10)

    def test_multiturn_supervises_only_final_answer(self):
        tok = self.tokenizer()
        row = self.row()
        row["messages"][2:2] = [
            {"role": "assistant", "content": "Earlier proposal has not been applied."},
            {"role": "user", "content": "Cancel that. Increase extension pressure by 1 psi."},
        ]
        encoded = encode_answer(tok, row, 2048)
        text = tok.decode([t for t in encoded["labels"] if t != -100], skip_special_tokens=True)
        self.assertEqual(json.loads(text), json.loads(row["messages"][-1]["content"]))

    def test_actual_phi_lora_training_and_adapter_reload(self):
        import torch
        from peft import LoraConfig, PeftModel, TaskType, get_peft_model
        from transformers import (
            DataCollatorForSeq2Seq,
            Phi3Config,
            Phi3ForCausalLM,
            Trainer,
            TrainingArguments,
        )

        # Phi-4-mini ships as model_type "phi3", so these are its real model classes.
        torch.set_num_threads(1)
        tok = self.tokenizer()
        config = Phi3Config(
            vocab_size=len(tok),
            hidden_size=64,
            intermediate_size=128,
            num_hidden_layers=2,
            num_attention_heads=4,
            num_key_value_heads=4,
            max_position_embeddings=2048,
            original_max_position_embeddings=2048,
            pad_token_id=tok.pad_token_id,
            bos_token_id=tok.bos_token_id,
            eos_token_id=tok.eos_token_id,
        )
        model = get_peft_model(
            Phi3ForCausalLM(config),
            LoraConfig(r=4, lora_alpha=8, target_modules="all-linear", task_type=TaskType.CAUSAL_LM),
        )
        model.config.use_cache = False
        before = {key: val.detach().clone() for key, val in model.named_parameters() if val.requires_grad}
        rows = [self.row(), self.row()]
        dataset = EncodedDataset(tok, rows, 2048)
        with tempfile.TemporaryDirectory() as directory:
            trainer = Trainer(
                model=model,
                args=TrainingArguments(
                    output_dir=directory,
                    use_cpu=True,
                    max_steps=1,
                    per_device_train_batch_size=1,
                    learning_rate=1e-3,
                    report_to="none",
                    save_strategy="no",
                    gradient_checkpointing=True,
                    gradient_checkpointing_kwargs={"use_reentrant": False},
                    dataloader_pin_memory=False,
                    disable_tqdm=True,
                ),
                train_dataset=dataset,
                data_collator=DataCollatorForSeq2Seq(tok, padding=True, label_pad_token_id=-100),
                processing_class=tok,
            )
            result = trainer.train()
            self.assertTrue(torch.isfinite(torch.tensor(result.training_loss)))
            self.assertTrue(
                any(
                    not torch.equal(before[key], value)
                    for key, value in model.named_parameters()
                    if key in before
                )
            )
            model.save_pretrained(directory)
            loaded = PeftModel.from_pretrained(Phi3ForCausalLM(config), directory)
            for key, val in model.named_parameters():
                if "lora_" in key:
                    self.assertTrue(torch.equal(val, dict(loaded.named_parameters())[key]))

    def tiny_model(self, tok):
        from transformers import Phi3Config, Phi3ForCausalLM

        return Phi3ForCausalLM(
            Phi3Config(
                vocab_size=len(tok), hidden_size=64, intermediate_size=128, num_hidden_layers=2,
                num_attention_heads=4, num_key_value_heads=4, max_position_embeddings=2048,
                original_max_position_embeddings=2048, pad_token_id=tok.pad_token_id,
                bos_token_id=tok.bos_token_id, eos_token_id=tok.eos_token_id,
            )
        )

    def test_batched_answers_match_single_answers(self):
        tok = self.tokenizer()
        model = self.tiny_model(tok).eval()
        short = [{"role": "user", "content": "Stop."}]
        prompts = [self.row()["messages"][:-1], short]
        side = tok.padding_side
        batched = generate_answers(model, tok, prompts, 8)
        self.assertEqual(batched, [generate_answers(model, tok, [p], 8)[0] for p in prompts])
        self.assertEqual(tok.padding_side, side)

    def test_best_checkpoint_follows_decisions_not_loss(self):
        from transformers import DataCollatorForSeq2Seq, EarlyStoppingCallback, TrainingArguments

        tok = self.tokenizer()
        row = self.row()
        right = row["messages"][-1]["content"]
        dataset = EncodedDataset(tok, [row], 2048)
        # Correct after epoch 1 only, while the loss keeps falling.
        answers = [[right], ["not JSON"], ["not JSON"], ["not JSON"]]
        with tempfile.TemporaryDirectory() as directory, mock.patch(
            "train.generate_answers", side_effect=answers
        ):
            trainer = decision_trainer(
                records=[row],
                model=self.tiny_model(tok),
                args=TrainingArguments(
                    output_dir=directory, use_cpu=True, num_train_epochs=4, learning_rate=1e-3,
                    per_device_train_batch_size=1, per_device_eval_batch_size=1, report_to="none",
                    eval_strategy="epoch", save_strategy="epoch", load_best_model_at_end=True,
                    metric_for_best_model="decision_with_guard", greater_is_better=True,
                    prediction_loss_only=True, dataloader_pin_memory=False, disable_tqdm=True,
                ),
                train_dataset=dataset,
                eval_dataset=dataset,
                data_collator=DataCollatorForSeq2Seq(tok, padding=True, label_pad_token_id=-100),
                processing_class=tok,
                callbacks=[EarlyStoppingCallback(early_stopping_patience=2)],
            )
            trainer.train()
            logs = [entry for entry in trainer.state.log_history if "eval_loss" in entry]
            self.assertEqual([e["eval_decision_with_guard"] for e in logs], [1.0, 0.0, 0.0])  # stopped early
            self.assertLess(logs[-1]["eval_loss"], logs[0]["eval_loss"])
            self.assertTrue(trainer.state.best_model_checkpoint.endswith("checkpoint-1"))

    def test_device_resolution_and_cpu_preflight(self):
        import torch

        self.assertEqual(resolve_device("cpu"), "cpu")
        self.assertEqual(resolve_dtype("cpu", "auto"), (torch.float32, "fp32"))
        report = preflight("cpu", "fp32")
        self.assertEqual(report["device"], "cpu")
        self.assertEqual(report["forward_backward"], "passed")
        self.assertEqual(report["sdpa_forward_backward"], "passed")


if __name__ == "__main__":
    unittest.main()

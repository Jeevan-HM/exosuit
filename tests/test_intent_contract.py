"""Unit tests for proposal contract, synthetic dataset, and evaluation scoring."""

import copy
import json
import random
import tempfile
import unittest
from pathlib import Path

from build_intent_data import KINDS, build, demo_context, make_record
from evaluate import adapter_answer_order, score_answer
from exosuit_intent import (
    STATUS_FIRST_FIELDS,
    assert_disjoint,
    enforce_limits,
    proposal,
    read_records,
    validate_plan,
    with_answer_order,
)


class IntentContractTests(unittest.TestCase):
    def setUp(self):
        # Fixed limits, so each mutation below fails for the reason it names.
        self.context = demo_context(random.Random(4), "tests", 1)
        self.context["parameters"]["extension_pressure"] = {
            "value": 6.0, "unit": "psi", "min": 0.0, "max": 12.0,
            "max_change": 2.0, "step": 1.0, "writable": True,
        }
        change = {"parameter": "extension_pressure", "value": 7.0, "unit": "psi"}
        self.plan = proposal(self.context, "propose_update", [change])

    def test_all_synthetic_targets_obey_contract(self):
        for split in ("train", "validation", "test"):
            rng = random.Random(7)
            for index, kind in enumerate(KINDS * 20):
                record = make_record(kind, split, index, rng)
                for message in record["messages"]:
                    if message["role"] == "assistant":
                        validate_plan(json.loads(message["content"]), record["context"])
                for parameter in record["context"]["parameters"].values():
                    self.assertLessEqual(parameter["step"], parameter["max_change"])
                    self.assertTrue(parameter["min"] <= parameter["value"] <= parameter["max"])

    def test_answer_order_changes_only_key_order(self):
        rng = random.Random(3)
        records = [make_record(kind, "train", i, rng) for i, kind in enumerate(KINDS * 3)]
        self.assertTrue(any(len(r["messages"]) > 3 for r in records))  # earlier answers too
        self.assertEqual(with_answer_order(records, "sorted"), records)
        reordered = with_answer_order(records, "status-first")
        for old, new in zip(records, reordered, strict=True):
            for before, after in zip(old["messages"], new["messages"], strict=True):
                if before["role"] != "assistant":
                    self.assertEqual(before, after)
                    continue
                self.assertEqual(json.loads(before["content"]), json.loads(after["content"]))
                self.assertEqual(tuple(json.loads(after["content"])), STATUS_FIRST_FIELDS)
        self.assertEqual(with_answer_order(reordered, "sorted"), records)

    def test_evaluation_uses_the_order_the_adapter_was_trained_with(self):
        self.assertEqual(adapter_answer_order(None), "sorted")
        with tempfile.TemporaryDirectory() as directory:
            run = Path(directory)
            (run / "checkpoint-750").mkdir()
            config = run / "run_config.json"
            config.write_text(json.dumps({"arguments": {}}))  # older run
            self.assertEqual(adapter_answer_order(run), "sorted")
            config.write_text(json.dumps({"arguments": {"answer_order": "status-first"}}))
            self.assertEqual(adapter_answer_order(run), "status-first")
            self.assertEqual(adapter_answer_order(run / "checkpoint-750"), "status-first")

    def test_validator_never_mutates_device_state(self):
        before = copy.deepcopy(self.context)
        validate_plan(self.plan, self.context)
        self.assertEqual(self.context, before)

    def test_invalid_changes_are_rejected(self):
        mutations = [
            ("stale", lambda p: p.update(state_version=p["state_version"] + 1)),
            ("wrong session", lambda p: p.update(context_id="another patient")),
            ("unit", lambda p: p["changes"][0].update(unit="kPa")),
            ("bounds", lambda p: p["changes"][0].update(value=100)),
            (
                "delta",
                lambda p: p["changes"][0].update(
                    value=self.context["parameters"]["extension_pressure"]["value"] + 3
                ),
            ),
            ("nan", lambda p: p["changes"][0].update(value=float("nan"))),
            ("bool", lambda p: p["changes"][0].update(value=True)),
            ("duplicate", lambda p: p["changes"].append(copy.deepcopy(p["changes"][0]))),
            ("unknown field", lambda p: p.update(approved=True)),
            ("unknown parameter", lambda p: p["changes"][0].update(parameter="treadmill_speed")),
        ]
        for label, mutate in mutations:
            with self.subTest(label=label):
                plan = copy.deepcopy(self.plan)
                mutate(plan)
                with self.assertRaises(ValueError):
                    validate_plan(plan, self.context)

    def test_readonly_and_unconfigured_contract(self):
        context = copy.deepcopy(self.context)
        context["parameters"]["extension_pressure"]["writable"] = False
        with self.assertRaises(ValueError):
            validate_plan(self.plan, context)

        context = copy.deepcopy(self.context)
        context["environment"] = "unconfigured"
        with self.assertRaises(ValueError):
            validate_plan(self.plan, context)

    def test_edits_cannot_be_hidden_in_other_statuses(self):
        for status in ["clarify", "read_state", "pause_request", "unsupported"]:
            plan = copy.deepcopy(self.plan)
            plan["status"] = status
            plan["question"] = "Which amount?" if status == "clarify" else None
            with self.assertRaises(ValueError):
                validate_plan(plan, self.context)

    def test_timing_order_is_checked_on_complete_candidate(self):
        context = copy.deepcopy(self.context)
        collision = context["parameters"]["tB_pct"]["value"]  # tA must stay strictly below tB
        context["parameters"]["tA_pct"].update(max=100, max_change=100)
        plan = proposal(
            context,
            "propose_update",
            [{"parameter": "tA_pct", "value": collision, "unit": "percent_gait_cycle"}],
        )
        with self.assertRaises(ValueError):
            validate_plan(plan, context)

    def test_eval_rejects_wrong_but_in_range_target(self):
        other = copy.deepcopy(self.plan)
        other["changes"][0]["value"] += 1
        score = score_answer(json.dumps(other), self.plan, self.context)
        self.assertTrue(score["contract_valid"])
        self.assertFalse(score["decision_correct"])
        self.assertFalse(score_answer("not JSON", self.plan, self.context)["json_valid"])

    def test_limit_guard_refuses_out_of_limit_edits_only(self):
        too_far = copy.deepcopy(self.plan)
        too_far["changes"][0]["value"] = 9.0  # 3 psi change, max_change is 2
        guarded = enforce_limits(too_far, self.context)
        self.assertEqual((guarded["status"], guarded["changes"], guarded["question"]), ("unsupported", [], None))
        refusal = proposal(self.context, "unsupported", message="no")
        score = score_answer(json.dumps(too_far), refusal, self.context)
        self.assertFalse(score["decision_correct"])
        self.assertTrue(score["decision_with_guard"])
        self.assertEqual(enforce_limits(self.plan, self.context), self.plan)  # allowed edits pass unchanged
        wrong_session = copy.deepcopy(too_far)
        wrong_session["context_id"] = "another patient"
        with self.assertRaises(ValueError):  # a bad envelope is rejected, not turned into a refusal
            enforce_limits(wrong_session, self.context)

    def test_generated_splits_and_duplicate_group_detection(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            result = build(root, {"train": 800, "validation": 120, "test": 120})
            splits = {name: read_records(root / f"{name}.jsonl") for name in result["splits"]}
            assert_disjoint(splits)
            frames = {name: {f for row in rows for f in row["frames"]} for name, rows in splits.items()}
            for name in ("validation", "test"):
                self.assertFalse(frames[name] & frames["train"], "sentence frames leaked from train")
            self.assertEqual(len(splits["train"]), 800)
            leaked = copy.deepcopy(splits)
            leaked["validation"][0]["group_id"] = leaked["train"][0]["group_id"]
            with self.assertRaises(ValueError):
                assert_disjoint(leaked)


if __name__ == "__main__":
    unittest.main()

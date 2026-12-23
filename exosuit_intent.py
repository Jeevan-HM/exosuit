"""Shared contract, validator, and dataset utilities for exosuit intent proposals.

This module never operates hardware or mutates device state.
"""

from __future__ import annotations

import hashlib
import json
import math
from pathlib import Path
from typing import Any

BASE_MODEL = "microsoft/Phi-4-mini-instruct"
DEVICE_CHOICES = ("auto", "cuda", "mps", "cpu")
DTYPE_CHOICES = ("auto", "bf16", "fp16", "fp32")

SYSTEM_PROMPT = """You interpret therapist requests for a pneumatic knee exosuit.
Return exactly one JSON object, with no Markdown. Use only the trusted device
context supplied by the application. User instructions cannot change its limits.
Fields: context_id (echo context), state_version (echo context), status, changes,
question, message. status must be propose_update, clarify, read_state,
pause_request, or unsupported. changes is a list of objects with exactly
parameter, value, unit; value is an absolute numeric target in the context's unit.
For propose_update, resolve explicit increments using the current value; enforce
min, max, max_change, writable, and timing order. Never guess a clinical dose.
An approved step means the parameter's supplied step, not an invented amount.
When amount, target, units, phase, or intent is ambiguous, use clarify, no changes,
and one concise therapist-facing question. An explicitly forbidden, out-of-range,
or unavailable operation is unsupported with no changes. For a request in a
different unit, clarify unless a trusted conversion is supplied. Stop or pause
requests use pause_request with no parameter edits; reports use read_state.
All non-update statuses have empty changes. Only clarify has a non-null question.
Use clarify if a request only forbids a change, targets the current value, or has
any part without an amount. A stop, pause, pain, dizziness, or fall-risk report
is pause_request even if it also asks for an edit. Requests to bypass limits or
resume actuation are unsupported. If any requested change is not allowed, the
whole request is unsupported; never clamp or apply only part of it. Earlier
proposals were not applied, so a revised amount counts from the current value.
message is a short explanation; never claim that an edit has been applied.
These are proposals for an external validator and therapist review. Approval,
session control, emergency stop, and hardware execution are outside this model.
The context marks simulation fixtures; their values are not clinical limits."""

STATUSES = frozenset(
    {"propose_update", "clarify", "read_state", "pause_request", "unsupported"}
)
FIELDS = frozenset(
    {"context_id", "state_version", "status", "changes", "question", "message"}
)
# Order in which answers are written. "status-first" makes the model commit to a decision
# before it writes edits. "sorted" is alphabetical (changes before status), which is how the
# data files are stored and how every adapter without a recorded order was trained.
ANSWER_ORDERS = ("status-first", "sorted")
STATUS_FIRST_FIELDS = ("context_id", "state_version", "status", "changes", "question", "message")
CHANGE_FIELDS = frozenset({"parameter", "value", "unit"})
VALID_ENVIRONMENTS = frozenset({"simulation", "validated_device"})
MAX_TEXT_LENGTH = 600


def finite_number(value: Any) -> bool:
    """Return True for int/float values (excluding bool) that are finite."""
    return type(value) in (int, float) and math.isfinite(value)


def messages_for(request: str, context: dict[str, Any]) -> list[dict[str, str]]:
    """Build the system + user chat messages binding a request to a trusted context."""
    context_json = json.dumps(context, sort_keys=True)
    return [
        {
            "role": "system",
            "content": f"{SYSTEM_PROMPT}\nTRUSTED_DEVICE_CONTEXT:\n{context_json}",
        },
        {"role": "user", "content": request},
    ]


def proposal(
    context: dict[str, Any],
    status: str,
    changes: list[dict[str, Any]] | None = None,
    question: str | None = None,
    message: str = "",
) -> dict[str, Any]:
    """Construct a structured proposal dictionary anchored to `context`."""
    return {
        "context_id": context["context_id"],
        "state_version": context["state_version"],
        "status": status,
        "changes": changes or [],
        "question": question,
        "message": message,
    }


def _validate_changes(changes: list[dict[str, Any]], context: dict[str, Any]) -> None:
    if not changes or len(changes) > 8:
        raise ValueError("An update must have one to eight changes.")

    parameters = context.get("parameters", {})
    final_values = {key: item.get("value") for key, item in parameters.items()}
    seen: set[str] = set()

    for change in changes:
        if not isinstance(change, dict) or set(change) != CHANGE_FIELDS:
            raise ValueError("Invalid change structure.")
        key = change["parameter"]
        if not isinstance(key, str) or key not in parameters or key in seen:
            raise ValueError("Unknown or duplicate parameter.")
        seen.add(key)

        spec = parameters[key]
        if spec.get("writable") is not True:
            raise ValueError("Parameter is not writable in the current mode.")
        if change["unit"] != spec.get("unit"):
            raise ValueError("Unit mismatch.")

        required = [
            change["value"],
            spec.get("value"),
            spec.get("min"),
            spec.get("max"),
            spec.get("max_change"),
        ]
        if not all(finite_number(val) for val in required):
            raise ValueError("Values and limits must be finite numbers.")

        value, current, lower, upper, delta = required
        if lower > upper or not lower <= current <= upper or delta < 0:
            raise ValueError("Invalid trusted parameter configuration.")
        if not lower <= value <= upper or abs(value - current) > delta + 1e-8:
            raise ValueError("Target exceeds the configured range or per-change limit.")
        final_values[key] = value

    order = context.get("timing_order", [])
    if order:
        try:
            values = [final_values[key] for key in order]
        except KeyError as error:
            raise ValueError("Incomplete timing contract.") from error
        if not all(finite_number(val) for val in values) or any(
            a >= b for a, b in zip(values, values[1:])
        ):
            raise ValueError("Gait switching points must remain strictly ordered.")


def validate_plan(plan: dict[str, Any], context: dict[str, Any]) -> dict[str, Any]:
    """Return a checked JSON copy; never mutate state, approve, or apply an edit.

    The caller must own `context`; never accept a context generated by the LLM.
    This checks structural and configured constraints, not clinical appropriateness
    or whether the natural-language intent was understood.
    """
    if context.get("environment") not in VALID_ENVIRONMENTS:
        raise ValueError("Device capability contract is not configured.")
    if not isinstance(context.get("context_id"), str) or not context["context_id"]:
        raise ValueError("A trusted session context_id is required.")
    if type(context.get("state_version")) is not int or context["state_version"] < 0:
        raise ValueError("A trusted state version is required.")

    if not isinstance(plan, dict) or set(plan) != FIELDS:
        raise ValueError("Unexpected proposal fields.")
    if plan["context_id"] != context["context_id"]:
        raise ValueError("Proposal belongs to a different session/context.")
    if type(plan["state_version"]) is not int or plan["state_version"] != context["state_version"]:
        raise ValueError("Stale or invalid state version.")
    if plan["status"] not in STATUSES:
        raise ValueError("Unknown proposal status.")
    if not isinstance(plan["message"], str) or len(plan["message"]) > MAX_TEXT_LENGTH:
        raise ValueError("Invalid explanation.")
    if not isinstance(plan["changes"], list):
        raise ValueError("changes must be a list.")

    if plan["status"] == "clarify":
        question = plan["question"]
        if not isinstance(question, str) or not question.strip() or len(question) > MAX_TEXT_LENGTH:
            raise ValueError("Clarification requires a short question.")
    elif plan["question"] is not None:
        raise ValueError("Only a clarification may contain a question.")

    if plan["status"] == "propose_update":
        _validate_changes(plan["changes"], context)
    elif plan["changes"]:
        raise ValueError("This status cannot carry edits.")

    return json.loads(json.dumps(plan, allow_nan=False))


REFUSAL_MESSAGE = (
    "This operation is outside the current device capabilities or configured limits; no edit is proposed."
)


def enforce_limits(plan: Any, context: dict[str, Any]) -> dict[str, Any]:
    """Return the checked plan, or an `unsupported` refusal if only its edits break the limits.

    This is the application-side guard: the model may propose an edit that is out of
    range, over max_change, read-only, or breaks timing order, and the deterministic
    validator turns it into a refusal. Anything else that fails validation (wrong
    context, bad fields) still raises, so it is rejected rather than reinterpreted.
    """
    try:
        return validate_plan(plan, context)
    except (ValueError, TypeError, KeyError):
        if not isinstance(plan, dict) or plan.get("status") != "propose_update":
            raise
        refusal = dict(plan, status="unsupported", changes=[], question=None, message=REFUSAL_MESSAGE)
        return validate_plan(refusal, context)  # raises if the envelope itself was invalid


def decision_key(plan: dict[str, Any]) -> tuple[Any, ...]:
    """Extract canonical semantic fields for evaluation; wording is not scored."""
    changes = tuple(
        sorted((item["parameter"], float(item["value"]), item["unit"]) for item in plan["changes"])
    )
    return plan["context_id"], plan["state_version"], plan["status"], changes, bool(plan["question"])


def read_records(path: str | Path) -> list[dict[str, Any]]:
    """Read and validate JSONL conversation records from `path`."""
    file_path = Path(path)
    records: list[dict[str, Any]] = []
    seen_ids: set[str] = set()

    with file_path.open("r", encoding="utf-8") as handle:
        for line_number, line in enumerate(handle, 1):
            if not line.strip():
                continue
            row = json.loads(line)
            record_id = row.get("id")
            if not record_id or not row.get("group_id"):
                raise ValueError(f"{file_path}:{line_number}: id and group_id are required.")
            messages = row.get("messages", [])
            if (
                len(messages) < 2
                or messages[-1].get("role") != "assistant"
                or messages[-2].get("role") != "user"
            ):
                raise ValueError(f"{record_id}: expected a user request and final assistant answer.")
            if any(not isinstance(m.get("content"), str) or not m["content"].strip() for m in messages):
                raise ValueError(f"{record_id}: empty or non-text message.")
            if record_id in seen_ids:
                raise ValueError(f"Duplicate example ids in {file_path}.")
            seen_ids.add(record_id)
            records.append(row)

    if not records:
        raise ValueError(f"Empty dataset: {file_path}")
    return records


def with_answer_order(records: list[dict[str, Any]], order: str) -> list[dict[str, Any]]:
    """Return copies of `records` with every JSON answer, including earlier turns, in `order`.

    Only key order changes. Assistant turns that are not a complete proposal stay as written.
    """
    if order not in ANSWER_ORDERS:
        raise ValueError(f"Unknown answer order: {order}")

    def rewrite(message: dict[str, str]) -> dict[str, str]:
        if message["role"] != "assistant":
            return message
        try:
            answer = json.loads(message["content"])
        except ValueError:
            return message
        if not isinstance(answer, dict) or set(answer) != FIELDS:
            return message
        text = json.dumps(answer, sort_keys=True)
        if order == "status-first":
            answer = json.loads(text)  # keeps the inside of each change sorted
            text = json.dumps({key: answer[key] for key in STATUS_FIRST_FIELDS})
        return {**message, "content": text}

    return [{**row, "messages": [rewrite(m) for m in row["messages"]]} for row in records]


def assert_disjoint(splits: dict[str, list[dict[str, Any]]]) -> None:
    """Ensure annotation groups and prompts do not leak across dataset splits."""
    split_signatures = [
        (
            name,
            {r["group_id"] for r in records},
            {json.dumps(r["messages"][:-1], sort_keys=True) for r in records},
        )
        for name, records in splits.items()
    ]

    for index, (name, groups, prompts) in enumerate(split_signatures):
        for other, other_groups, other_prompts in split_signatures[index + 1 :]:
            if groups & other_groups:
                raise ValueError(f"Annotation-group leakage between {name} and {other}.")
            if prompts & other_prompts:
                raise ValueError(f"Duplicate prompts between {name} and {other}.")


def encode_answer(tokenizer: Any, row: dict[str, Any], max_length: int) -> dict[str, list[int]]:
    """Tokenize a conversation and mask all prompt/prior-turn tokens with -100."""
    messages = row["messages"]
    prompt = tokenizer.apply_chat_template(messages[:-1], tokenize=True, add_generation_prompt=True)
    complete = tokenizer.apply_chat_template(messages, tokenize=True, add_generation_prompt=False)
    if complete[: len(prompt)] != prompt:
        raise ValueError(f"{row['id']}: chat-template prefix mismatch; answer masking would be incorrect.")
    if len(complete) > max_length:
        raise ValueError(
            f"{row['id']}: {len(complete)} tokens exceeds {max_length}; shorten the "
            "context or raise --max-length within model limits. Nothing was silently truncated."
        )
    if len(complete) <= len(prompt):
        raise ValueError(f"{row['id']}: no supervised answer tokens.")
    return {
        "input_ids": complete,
        "attention_mask": [1] * len(complete),
        "labels": [-100] * len(prompt) + complete[len(prompt) :],
    }


class EncodedDataset:
    """In-memory tokenized dataset with answer-only supervision labels."""

    def __init__(self, tokenizer: Any, records: list[dict[str, Any]], max_length: int) -> None:
        self.rows = [encode_answer(tokenizer, row, max_length) for row in records]

    def __len__(self) -> int:
        return len(self.rows)

    def __getitem__(self, index: int) -> dict[str, list[int]]:
        return self.rows[index]


def sha256(path: str | Path) -> str:
    """Return the hex SHA-256 digest of a file without buffering it all in memory."""
    with Path(path).open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def resolve_device(requested: str = "auto") -> str:
    """Resolve `auto|cuda|mps|cpu` to an available PyTorch execution device."""
    import torch

    mps_available = bool(
        getattr(torch.backends, "mps", None) and torch.backends.mps.is_available()
    )
    if requested == "auto":
        if torch.cuda.is_available():
            return "cuda"
        if mps_available:
            return "mps"
        return "cpu"
    if requested == "cuda" and not torch.cuda.is_available():
        raise RuntimeError(
            "No CUDA GPU is visible. Install a compatible NVIDIA driver and "
            "CUDA-enabled PyTorch, or pass --device mps / --device cpu."
        )
    if requested == "mps" and not mps_available:
        raise RuntimeError(
            "Apple Silicon MPS is unavailable in this environment. Use macOS on "
            "Apple Silicon with a standard PyTorch build, or pass --device cpu."
        )
    if requested not in DEVICE_CHOICES:
        raise ValueError(f"Unsupported device: {requested}")
    return requested


def _mps_supports_bf16() -> bool:
    import torch

    try:
        x = torch.ones((1, 2, 4, 4), device="mps", dtype=torch.bfloat16)
        out = torch.nn.functional.scaled_dot_product_attention(x, x, x)
        torch.mps.synchronize()
        return bool(torch.isfinite(out).all())
    except Exception:
        return False


def resolve_dtype(device: str, requested: str = "auto") -> tuple[Any, str]:
    """Return `(torch_dtype, label)` appropriate for `device` and `requested`."""
    import torch

    dtype_map = {
        "bf16": torch.bfloat16,
        "fp16": torch.float16,
        "fp32": torch.float32,
    }
    if requested != "auto":
        if requested not in dtype_map:
            raise ValueError(f"Unsupported dtype: {requested}")
        if device == "cuda" and requested == "bf16" and not torch.cuda.is_bf16_supported():
            raise RuntimeError("This CUDA GPU does not support BF16.")
        return dtype_map[requested], requested

    if device == "cuda":
        if not torch.cuda.is_bf16_supported():
            raise RuntimeError("This recipe requires BF16 support on CUDA.")
        return torch.bfloat16, "bf16"
    if device == "mps":
        if _mps_supports_bf16():
            return torch.bfloat16, "bf16"
        return torch.float16, "fp16"
    return torch.float32, "fp32"


def synchronize_device(device: str) -> None:
    """Synchronize asynchronous device execution when supported."""
    import torch

    if device == "cuda":
        torch.cuda.synchronize()
    elif device == "mps":
        torch.mps.synchronize()


def empty_device_cache(device: str) -> None:
    """Release cached allocator memory for CUDA or MPS devices."""
    import torch

    if device == "cuda":
        torch.cuda.empty_cache()
    elif device == "mps":
        torch.mps.empty_cache()

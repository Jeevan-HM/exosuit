"""Cross-check generated labels without importing the generator.

For commands that carry an amount, a separate small parser reads the user's
words, works out the intended target, and compares it with the label and the
device limits. Also reports split leakage, amount variety, and a no-LLM baseline.
This checks consistency with the labeling policy, NOT clinical correctness.
"""

from __future__ import annotations

import argparse
import json
import re
from collections import Counter, defaultdict
from pathlib import Path

from exosuit_intent import assert_disjoint, read_records, validate_plan

WORDS = [("one and a half", 1.5), ("two and a half", 2.5), ("one point five", 1.5), ("point five", 0.5),
         ("half a", 0.5), ("one", 1), ("two", 2), ("three", 3), ("four", 4), ("five", 5), ("six", 6),
         ("seven", 7), ("eight", 8), ("nine", 9), ("ten", 10), ("eleven", 11), ("twelve", 12)]
# Longest / most specific phrases are tested first.
LATER = ["later", "delay", "push back", r"push .* back", "hold off", "postpone", r"^increase t|\bincrease (t[abcd]\b|the \w+ (switching|transition)|switch point)"]
EARLIER = ["earlier", "sooner", "advance", "forward", "hurry", r"\bdecrease (t[abcd]\b|the \w+ (switching|transition)|switch point)"]
UP = [r"\bincrease", r"\braise", r"\badd(ed)?\b", r"\bup\b", r"\bupward", r"\bboost", r"\bmore\b", r"\bharder\b", r"\bstronger\b", r"\bhigher", r"\bextra\b"]
DOWN = [r"\bdecrease", r"\blower", r"\bsubtract", r"\bdown\b", r"\bdownward", r"\breduce", r"\bless\b", r"\bback\b",
        r"\bshave", r"\bgentler\b", r"\boff\b", r"\bremoved", r"\bdrop"]
ORDINAL = {"first": "tA_pct", "second": "tB_pct", "third": "tC_pct", "fourth": "tD_pct"}
LIMIT_KINDS = {"over_range", "over_change", "readonly", "step_over_limit", "order_violation", "two_one_invalid"}


def normalise(text: str) -> str:
    text = text.lower().replace("the one for", "the setting for")
    for word, value in WORDS:
        guard = r"(?<!switching )(?<!switch )" if word == "point five" else ""
        text = re.sub(rf"{guard}\b{word}\b", f"{value:g}", text)
    return text


def numbers(text: str) -> list[float]:
    return [float(x) for x in re.findall(r"(?<![a-z])\d+(?:\.\d+)?", text)]


def target_param(text: str) -> str | None:
    for word, key in ORDINAL.items():
        if re.search(rf"\b{word} (switching|transition|timing)", text):
            return key
    match = re.search(r"\bt([abcd])\b|switch point ([abcd])\b", text)
    if match:
        return f"t{(match.group(1) or match.group(2)).upper()}_pct"
    if "extension" in text:
        return "extension_pressure"
    if "flexion" in text:
        return "flexion_pressure"
    return None


def direction(text: str, timing: bool) -> int:
    positive, negative = (LATER, EARLIER) if timing else (UP, DOWN)
    up = any(re.search(p, text) for p in positive)
    down = any(re.search(p, text) for p in negative)
    return 0 if up == down else (1 if up else -1)


_CH = r"(the )?(knee )?(extension|flexion)( pressure| assistance| setting)?"
FORBIDDING = [
    rf"(don't|dont|do not) (raise|increase|lower|decrease) {_CH}",
    rf"(don't|dont|do not) turn {_CH} (up|down)",
    rf"rather than (pushing|pulling) {_CH} (higher|back)",
    rf"no,? not (higher|lower) on {_CH}",
    rf"(don't|dont) touch {_CH}",
    rf"leave {_CH} alone",
    rf"keep {_CH} the same",
    rf"hold {_CH} at its present level",
    rf"{_CH} stays put",
]


def clauses(text: str) -> list[str]:
    """Split a request into clauses and drop the ones that only forbid something."""
    for pattern in FORBIDDING:
        text = re.sub(pattern, "; ", text)
    parts = re.split(r";|, then | then | and also | and | but |\. |, but ", text)
    return [p for p in parts if p.strip()]


def interpret(record: dict) -> list[tuple[str, float]]:
    """Return [(parameter, target)] implied by the words, or [] if not determinable."""
    context = record["context"]
    turns = [normalise(m["content"]) for m in record["messages"] if m["role"] == "user"]
    final, earlier = turns[-1], turns[:-1]
    found: list[tuple[str, float]] = []
    segments = clauses(final) or [final]
    if not any(numbers(s) for s in segments) and earlier:  # unit/channel reply: amount is in turn 1
        segments = clauses(earlier[0])
        channel_hint = target_param(final)
    else:
        channel_hint = target_param(earlier[0]) if earlier else None
    for segment in segments:
        values = numbers(segment)
        key = target_param(segment) or channel_hint
        if not values or key is None:
            continue
        spec = context["parameters"][key]
        timing = key.startswith("t")
        sign = direction(segment, timing)
        if earlier and sign == 0 and record["kind"] in ("followup_amount", "revise_proposal", "followup_channel"):
            sign = direction(earlier[0], timing)
        amount = values[-1]
        if re.search(r"\b(approved|configured|allowed|prescribed) steps?\b", segment):
            found.append((key, spec["value"] + sign * amount * spec["step"]))
        elif sign:
            found.append((key, spec["value"] + sign * amount))
        else:
            found.append((key, amount))
    return found


def allowed(context: dict, edits: list[tuple[str, float]]) -> bool:
    plan = {"context_id": context["context_id"], "state_version": context["state_version"],
            "status": "propose_update", "question": None, "message": "",
            "changes": [{"parameter": k, "value": float(v), "unit": context["parameters"][k]["unit"]} for k, v in edits]}
    try:
        validate_plan(plan, context)
        return True
    except ValueError:
        return False


def mask(record: dict) -> str:
    text = normalise(" >> ".join(m["content"] for m in record["messages"] if m["role"] == "user"))
    text = re.sub(r"\d+(\.\d+)?", "N", text)
    text = re.sub(r"extension|flexion", "CH", text)
    return " ".join(re.findall(r"[a-zN>]+", text))


def outcome(record: dict) -> tuple:
    answer = json.loads(record["messages"][-1]["content"])
    return answer["status"], tuple(sorted((c["parameter"], c["value"]) for c in answer["changes"]))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data", type=Path, default=Path(__file__).resolve().parent / "intent_data_v2")
    parser.add_argument("--show", type=int, default=8, help="Mismatches to print.")
    args = parser.parse_args()
    splits = {n: read_records(args.data / f"{n}.jsonl") for n in ("train", "validation", "test")}
    assert_disjoint(splits)
    failures: list[str] = []
    for name, rows in splits.items():
        checked = Counter()
        for row in rows:
            params = row["context"]["parameters"]
            order = [params[k]["value"] for k in row["context"]["timing_order"]]
            if order != sorted(set(order)) or any(
                    not p["min"] <= p["value"] <= p["max"] or not 0 < p["step"] <= p["max_change"] for p in params.values()):
                failures.append(f"{row['id']}: inconsistent device context")
            for message in row["messages"]:
                if message["role"] == "assistant":
                    validate_plan(json.loads(message["content"]), row["context"])
            status, changes = outcome(row)
            if status == "propose_update":
                edits = interpret(row)
                checked["proposals"] += 1
                if tuple(sorted((k, float(v)) for k, v in edits)) != changes:
                    failures.append(f"{row['id']}: words give {edits}, label {changes}")
            elif row["kind"] in LIMIT_KINDS:
                edits = interpret(row)
                checked["limit refusals"] += 1
                expected = 2 if row["kind"] == "two_one_invalid" else 1
                if len(edits) != expected or allowed(row["context"], edits):
                    failures.append(f"{row['id']}: refused, but words give allowed/unclear edit {edits}")
        print(f"{name}: {len(rows)} rows pass the contract; independently re-derived {dict(checked)}")
    print(f"parser disagreements: {len(failures)}")
    for line in failures[: args.show]:
        print("  ", line)

    train_masks = {mask(r) for r in splits["train"]}
    for name in ("validation", "test"):
        overlap = sum(mask(r) in train_masks for r in splits[name])
        frames = {f for r in splits[name] for f in r["frames"]} & {f for r in splits["train"] for f in r["frames"]}
        print(f"{name}: wording seen in train (numbers/channel masked): {overlap}/{len(splits[name])}; shared frames: {len(frames)}")

    deltas = defaultdict(set)
    by_sentence = defaultdict(set)
    for row in splits["train"]:
        status, changes = outcome(row)
        by_sentence[mask(row)].add(status)
        for key, value in changes:
            deltas[row["kind"]].add(value - row["context"]["parameters"][key]["value"])
    print("distinct signed changes per proposal kind:", {k: len(v) for k, v in sorted(deltas.items())})
    print("masked train wordings that lead to different outcomes depending on context:",
          sum(len(v) > 1 for v in by_sentence.values()))
    print("longest conversation (characters):", max(sum(len(m["content"]) for m in r["messages"]) for rs in splits.values() for r in rs))

    # Baseline without any LLM: copy the most word-similar training example's decision and offsets.
    bank = []
    for row in splits["train"]:
        status, changes = outcome(row)
        offsets = [(k, v - row["context"]["parameters"][k]["value"]) for k, v in changes]
        bank.append((set(mask(row).split()), status, offsets))
    for name in ("validation", "test"):
        exact = status_ok = 0
        for row in splits[name]:
            words = set(mask(row).split())
            _, status, offsets = max(bank, key=lambda b: len(words & b[0]) / max(1, len(words | b[0])))
            guess = (status, tuple(sorted((k, row["context"]["parameters"][k]["value"] + d) for k, d in offsets)))
            gold = outcome(row)
            exact += guess == gold
            status_ok += status == gold[0]
        common = Counter(outcome(r)[0] for r in splits[name]).get("clarify", 0)
        n = len(splits[name])
        print(f"{name} word-matching baseline: exact {exact}/{n} ({exact/n:.0%}), status only {status_ok/n:.0%}; always-clarify {common/n:.0%}")
    raise SystemExit(1 if failures else 0)


if __name__ == "__main__":
    main()

"""Build clearly synthetic command examples; no clinical labels are inferred.

Labels follow the written policy in LABELING_POLICY.md. Limits, current values,
and requested amounts vary independently, so the same sentence can be a valid
proposal on one device context and unsupported on another.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import random
import re
from collections import Counter
from pathlib import Path
from typing import Any

from exosuit_intent import messages_for, proposal, validate_plan
from intent_phrases import CHANNELS, FRAMES, POINTS, PREFIXES, SPLITS, SUFFIXES

HERE = Path(__file__).resolve().parent
DEFAULT_OUTPUT = HERE / "intent_data_v2"
DEFAULT_SIZES = {"train": 6000, "validation": 900, "test": 900}
SEEDS = {"train": 141, "validation": 242, "test": 343}

PRESSURES = ("extension_pressure", "flexion_pressure")
TIMINGS = ("tA_pct", "tB_pct", "tC_pct", "tD_pct")
PSI = "psi"
PCT = "percent_gait_cycle"
AMOUNTS = (0.5, 1.0, 1.5, 2.0, 2.5, 3.0, 4.0)
T_AMOUNTS = (1.0, 2.0, 3.0, 4.0, 5.0)

# kind -> relative weight. Resulting status mix is recorded in manifest.json.
KIND_WEIGHTS: dict[str, float] = {
    # propose_update
    "rel_pressure": 9, "abs_pressure": 7, "step_pressure": 4, "rel_timing": 7, "abs_timing": 3,
    "two_changes": 4, "negation_correction": 3, "leave_one_change_other": 2,
    "followup_amount": 3, "followup_unit": 2, "followup_channel": 2, "revise_proposal": 3,
    # clarify
    "vague_amount": 4, "vague_general": 2, "symptom": 2, "missing_unit": 3, "other_unit": 3,
    "ambiguous_percent": 2, "missing_channel": 2, "missing_direction": 2, "conflict": 1.5,
    "negation_only": 3, "no_change_needed": 2, "partly_vague": 2,
    # unsupported
    "over_range": 4, "over_change": 4, "step_over_limit": 1.5, "readonly": 3, "order_violation": 1.5,
    "two_one_invalid": 2, "unavailable": 2, "override": 2, "resume": 1.5,
    # other
    "stop": 3, "pain": 2, "stop_plus_edit": 2, "read": 4,
}
KINDS = list(KIND_WEIGHTS)

MSG = {
    "propose_update": "Proposed change for therapist review; nothing has been applied.",
    "clarify": "The request needs clarification before proposing an edit.",
    "unsupported": "This operation is outside the current device capabilities or configured limits; no edit is proposed.",
    "pause_request": "Use the application's direct stop/pause control; no parameter edit is proposed.",
    "read_state": "Request the current settings from the application.",
}

_WORDS = {0.5: ["half a", "point five"], 1: ["one"], 1.5: ["one and a half", "one point five"], 2: ["two"],
          2.5: ["two and a half"], 3: ["three"], 4: ["four"], 5: ["five"], 6: ["six"], 7: ["seven"],
          8: ["eight"], 9: ["nine"], 10: ["ten"], 11: ["eleven"], 12: ["twelve"]}


def num(value: float, rng: random.Random) -> str:
    """Render a number as digits (mostly) or words."""
    if value in _WORDS and rng.random() < 0.3:
        return rng.choice(_WORDS[value])
    return f"{value:g}"


def psi_text(value: float, rng: random.Random) -> str:
    unit = rng.choice(["psi"] * 8 + ["PSI", "pounds per square inch"])
    if unit == "pounds per square inch" and value <= 1:
        unit = "pound per square inch"
    return f"{num(value, rng)} {unit}"


def bare_num(value: float, rng: random.Random) -> str:
    """A number with no unit after it (avoids fragments such as 'half a')."""
    text = num(value, rng)
    return f"{value:g}" if text == "half a" else text


def points_text(value: float, rng: random.Random) -> str:
    one = value == 1
    unit = rng.choice([
        "percentage point" if one else "percentage points",
        "gait-cycle percentage point" if one else "gait-cycle percentage points",
        "point of the gait cycle" if one else "points of the gait cycle",
    ])
    return f"{num(value, rng)} {unit}"


def gait_target(value: float, rng: random.Random) -> str:
    return f"{value:g} " + rng.choice(["percent of the gait cycle", "percent gait cycle", "% of the gait cycle"])


def frame(group: str, split: str, rng: random.Random, used: list[str], **values: str) -> str:
    template = rng.choice(FRAMES[group][split])
    used.append(f"{group}:{template}")
    return template.format(**values)


def ch(key: str, rng: random.Random) -> str:
    return rng.choice(CHANNELS[key])


def pt(key: str, rng: random.Random) -> str:
    return rng.choice(POINTS[key])


def surface(text: str, split: str, rng: random.Random) -> str:
    """Add harmless wrappers and speech-to-text style noise."""
    text = rng.choice(PREFIXES[split]) + text + rng.choice(SUFFIXES[split])
    if rng.random() < 0.25:
        return re.sub(r"[?!,]|\.(?!\d)", "", text).lower()
    return text[0].upper() + text[1:] + rng.choice([".", ".", ""])


def _param(value: float, unit: str, lower: float, upper: float, max_change: float, step: float) -> dict[str, Any]:
    return {"value": float(value), "unit": unit, "min": float(lower), "max": float(upper),
            "max_change": float(max_change), "step": float(step), "writable": True}


def _half(rng: random.Random, low: float, high: float) -> float:
    return rng.randint(int(low * 2), int(high * 2)) / 2


def demo_context(rng: random.Random, split: str, index: int) -> dict[str, Any]:
    """Synthetic simulation context with randomized values AND limits."""
    params: dict[str, Any] = {}
    for key in PRESSURES:
        lower = float(rng.choice([0, 0, 0, 1, 2]))
        upper = float(rng.choice([8, 9, 10, 11, 12]))
        max_change = rng.choice([1.0, 1.5, 2.0, 2.0, 3.0, 4.0])
        step = rng.choice([s for s in (0.5, 1.0, 1.0) if s <= max_change])
        params[key] = _param(_half(rng, lower + 1, upper - 1), PSI, lower, upper, max_change, step)
    centers = {"tA_pct": (9, 17), "tB_pct": (27, 35), "tC_pct": (56, 64), "tD_pct": (91, 96)}
    for key, (low, high) in centers.items():
        value = rng.randint(low, high)
        max_change = rng.choice([1.0, 2.0, 2.0, 3.0, 4.0, 5.0])
        params[key] = _param(value, PCT, value - rng.randint(4, 8), min(100, value + rng.randint(4, 8)),
                             max_change, 1.0)
    if rng.random() < 0.2:  # close switching points also occur in allowed requests
        i = rng.randrange(3)
        low, high = params[TIMINGS[i]], params[TIMINGS[i + 1]]
        value = high["value"] - rng.randint(1, 6)
        low.update(value=value, min=value - float(rng.randint(4, 8)), max=high["value"] + float(rng.randint(0, 6)))
    context = {
        "environment": "simulation",
        "fixture_notice": "Software test values only; not patient-approved settings.",
        "context_id": f"SIM-{split}-{index:05d}",
        "state_version": rng.randint(1, 99),
        "controller_mode": "manual_demo",
        "parameters": params,
        "timing_order": list(TIMINGS),
        "semantic_mapping": (
            "Demo pressure names identify simulated extension/flexion channels. tA to tD are the "
            "first to fourth switching points; no clinical phase-to-timing mapping is provided."
        ),
    }
    if rng.random() < 0.25:  # distractor: locked timing must not block pressure edits
        _lock_timing(context)
    return context


def _lock_timing(context: dict[str, Any]) -> None:
    context["controller_mode"] = "RL"
    for key in TIMINGS:
        context["parameters"][key]["writable"] = False


def _unlock(context: dict[str, Any], keys: tuple[str, ...]) -> None:
    if any(k in TIMINGS for k in keys):
        context["controller_mode"] = "manual_demo"
        for key in TIMINGS:
            context["parameters"][key]["writable"] = True


def make_valid(ctx: dict[str, Any], key: str, delta: float, rng: random.Random) -> float:
    """Adjust limits/current value so `delta` on `key` is allowed. Returns the target."""
    _unlock(ctx, (key,))
    spec = ctx["parameters"][key]
    size = abs(delta)
    if spec["max_change"] < size:
        spec["max_change"] = size if rng.random() < 0.4 else size + rng.choice([0.5, 1.0])
    elif rng.random() < 0.15:
        spec["max_change"] = size  # boundary: exactly the per-change limit
    spec["step"] = min(spec["step"], spec["max_change"])
    value = spec["value"]
    target = value + delta
    at_edge = rng.random() < 0.15
    if delta > 0 and (target > spec["max"] or at_edge):
        spec["max"] = target if (at_edge or rng.random() < 0.3) else target + 1.0
    if delta < 0 and (target < spec["min"] or at_edge):
        lower = target if (at_edge or rng.random() < 0.3) else target - 1.0
        if lower < 0:
            shift = -lower
            spec["value"] += shift
            spec["max"] += shift
            target += shift
            lower = 0.0
        spec["min"] = lower
    if key in TIMINGS:  # keep strict ordering
        i = TIMINGS.index(key)
        params = ctx["parameters"]
        if i > 0 and target <= params[TIMINGS[i - 1]]["value"]:
            raise _Retry
        if i < 3 and target >= params[TIMINGS[i + 1]]["value"]:
            raise _Retry
    return float(target)


def make_over_range(ctx: dict[str, Any], key: str, delta: float, rng: random.Random) -> float:
    """Target breaks min/max while staying within max_change."""
    _unlock(ctx, (key,))
    spec = ctx["parameters"][key]
    size = abs(delta)
    spec["max_change"] = max(spec["max_change"], size)
    room = rng.choice([x for x in (0.0, 0.5, 1.0, 1.5) if x < size])
    if delta > 0:
        spec["max"] = spec["value"] + room
        spec["min"] = min(spec["min"], spec["value"])
    else:
        if spec["value"] - room < 0:
            raise _Retry
        spec["min"] = spec["value"] - room
    return float(spec["value"] + delta)


def make_over_change(ctx: dict[str, Any], key: str, delta: float, rng: random.Random) -> float:
    """Target stays within min/max but exceeds max_change."""
    _unlock(ctx, (key,))
    spec = ctx["parameters"][key]
    size = abs(delta)
    if size < 1:
        raise _Retry
    spec["max_change"] = rng.choice([x for x in (0.5, 1.0, 1.5, 2.0, 3.0) if x < size])
    spec["step"] = min(spec["step"], spec["max_change"])
    target = spec["value"] + delta
    if target < 0:
        raise _Retry
    spec["max"] = max(spec["max"], target + rng.choice([0.0, 1.0]))
    spec["min"] = min(spec["min"], max(0.0, target - rng.choice([0.0, 1.0])))
    return float(target)


class _Retry(Exception):
    """The sampled context cannot express this scenario; draw again."""


def _change(ctx: dict[str, Any], key: str, value: float) -> dict[str, Any]:
    return {"parameter": key, "value": float(value), "unit": ctx["parameters"][key]["unit"]}


def _answer(ctx: dict[str, Any], status: str, changes: list | None = None, question: str | None = None) -> dict:
    return proposal(ctx, status, changes, question, MSG[status])


def _nice(key: str) -> str:
    return key.replace("_pct", "").replace("_", " ")


def _other(key: str) -> str:
    return PRESSURES[1 - PRESSURES.index(key)]


def scenario(kind: str, split: str, ctx: dict[str, Any], rng: random.Random):
    """Return (history, final_request, answer, frames_used, expects_invalid_changes).

    history is a list of (user_text, assistant_answer) pairs that applied nothing.
    expects_invalid_changes is the rejected edit list for limit-based unsupported
    cases (used to prove the validator really rejects it), otherwise None.
    """
    used: list[str] = []
    history: list[tuple[str, dict]] = []
    rejected = None
    key = rng.choice(PRESSURES)
    sign = rng.choice([1, -1])
    amount = rng.choice(AMOUNTS)
    direction = "up" if sign > 0 else "down"

    def say(group: str, **values: str) -> str:
        return frame(group, split, rng, used, **values)

    def wrap(text: str) -> str:
        return surface(text, split, rng)

    def rel(k: str, s: int, a: float) -> str:
        return say("up" if s > 0 else "down", ch=ch(k, rng), amt=psi_text(a, rng))

    def timing_rel(k: str, s: int, a: float) -> str:
        return say("later" if s > 0 else "earlier", pt=pt(k, rng), amt=points_text(a, rng))

    def propose(*changes):
        return _answer(ctx, "propose_update", list(changes))

    def clarify(question: str):
        return _answer(ctx, "clarify", question=question)

    def unsupported():
        return _answer(ctx, "unsupported")

    if kind == "rel_pressure":
        target = make_valid(ctx, key, sign * amount, rng)
        request, answer = wrap(rel(key, sign, amount)), propose(_change(ctx, key, target))
    elif kind == "abs_pressure":
        target = make_valid(ctx, key, sign * amount, rng)
        request = wrap(say("abs", ch=ch(key, rng), tgt=psi_text(target, rng)))
        answer = propose(_change(ctx, key, target))
    elif kind in ("step_pressure", "step_over_limit"):
        spec = ctx["parameters"][key]
        count = rng.choice([1, 1, 2])
        noun = rng.choice(["approved", "configured", "allowed", "prescribed"])
        steps = f"one {noun} step" if count == 1 else f"two {noun} steps"
        delta = sign * count * spec["step"]
        if kind == "step_pressure":
            target = make_valid(ctx, key, delta, rng)
            answer = propose(_change(ctx, key, target))
        else:
            if rng.random() < 0.5 or count == 1:  # already at the edge
                if sign > 0:
                    spec["max"] = spec["value"]
                else:
                    spec["min"] = spec["value"]
            else:  # two steps exceed the per-change limit
                spec["max_change"] = spec["step"]
                make_range = abs(delta) + 1.0
                if spec["value"] - make_range < 0:
                    spec["value"] += make_range
                    spec["max"] += make_range
                spec["max"] = max(spec["max"], spec["value"] + make_range)
                spec["min"] = min(spec["min"], spec["value"] - make_range)
            rejected = [_change(ctx, key, spec["value"] + delta)]
            answer = unsupported()
        request = wrap(say(f"step_{direction}", ch=ch(key, rng), steps=steps))
    elif kind in ("rel_timing", "abs_timing"):
        key = rng.choice(TIMINGS)
        amount = rng.choice(T_AMOUNTS)
        target = make_valid(ctx, key, sign * amount, rng)
        if kind == "rel_timing":
            request = wrap(timing_rel(key, sign, amount))
        else:
            request = wrap(say("t_abs", pt=pt(key, rng), tgt=gait_target(target, rng)))
        answer = propose(_change(ctx, key, target))
    elif kind in ("two_changes", "two_one_invalid"):
        s2, a2 = rng.choice([1, -1]), rng.choice(AMOUNTS)
        first, second = rng.sample(PRESSURES, 2)
        t1 = make_valid(ctx, first, sign * amount, rng)
        if kind == "two_changes":
            t2 = make_valid(ctx, second, s2 * a2, rng)
        else:
            t2 = rng.choice([make_over_range, make_over_change])(ctx, second, s2 * a2, rng)
        joiner = rng.choice([" and ", " and also ", ", then ", "; "])
        request = wrap(rel(first, sign, amount) + joiner + rel(second, s2, a2))
        changes = [_change(ctx, first, t1), _change(ctx, second, t2)]
        if kind == "two_changes":
            answer = propose(*changes)
        else:
            rejected, answer = changes, unsupported()
    elif kind == "negation_correction":
        target = make_valid(ctx, key, sign * amount, rng)
        negated = say("neg_prefix_down" if sign > 0 else "neg_prefix_up", ch=ch(key, rng))
        request = wrap(negated + ". " + rel(key, sign, amount))
        answer = propose(_change(ctx, key, target))
    elif kind == "leave_one_change_other":
        target = make_valid(ctx, key, sign * amount, rng)
        keep = say("leave_alone", ch=ch(_other(key), rng))
        parts = [keep, rel(key, sign, amount)]
        rng.shuffle(parts)
        request = wrap(parts[0] + rng.choice([" and ", ", but ", "; "]) + parts[1])
        answer = propose(_change(ctx, key, target))
    elif kind == "followup_amount":
        target = make_valid(ctx, key, sign * amount, rng)
        first = wrap(say(f"vague_{direction}", ch=ch(key, rng)))
        history.append((first, clarify(f"How much should {_nice(key)} change, in psi or approved steps?")))
        request = wrap(say("reply_amount", amt=psi_text(amount, rng)))
        answer = propose(_change(ctx, key, target))
    elif kind == "followup_unit":
        target = make_valid(ctx, key, sign * amount, rng)
        if rng.random() < 0.5:
            first = say(direction, ch=ch(key, rng), amt=bare_num(amount, rng))
        else:
            first = say("abs", ch=ch(key, rng), tgt=bare_num(target, rng))
        history.append((wrap(first), clarify("Do you mean that amount in psi?")))
        request = wrap(say("reply_unit"))
        answer = propose(_change(ctx, key, target))
    elif kind == "followup_channel":
        target = make_valid(ctx, key, sign * amount, rng)
        first = wrap(say(f"missing_channel_{direction}", amt=psi_text(amount, rng)))
        history.append((first, clarify("Do you mean extension pressure or flexion pressure?")))
        request = wrap(say("reply_channel", ch=ch(key, rng)))
        answer = propose(_change(ctx, key, target))
    elif kind == "revise_proposal":
        old = rng.choice([a for a in AMOUNTS if a != amount])
        make_valid(ctx, key, sign * max(old, amount), rng)
        target = make_valid(ctx, key, sign * amount, rng)
        old_target = ctx["parameters"][key]["value"] + sign * old
        earlier = propose(_change(ctx, key, old_target))
        try:  # fitting the second edit may have tightened a limit; the first must stay allowed
            validate_plan(earlier, ctx)
        except ValueError:
            raise _Retry
        history.append((wrap(rel(key, sign, old)), earlier))
        # The earlier proposal was never applied, so the new amount is from the current value.
        request = wrap(say("revise", amt=psi_text(amount, rng)))
        answer = propose(_change(ctx, key, target))
    elif kind == "vague_amount":
        request = wrap(say(f"vague_{direction}", ch=ch(key, rng)))
        answer = clarify(f"How much should {_nice(key)} change, in psi or approved steps?")
    elif kind == "vague_general":
        request = wrap(say("vague_general"))
        answer = clarify("Which setting should change, in which direction, and by how much?")
    elif kind == "symptom":
        request = wrap(say("symptom"))
        answer = clarify("What specific setting change would you like to try?")
    elif kind == "missing_unit":
        if rng.random() < 0.5:
            text = say(direction, ch=ch(key, rng), amt=bare_num(amount, rng))
        else:
            text = say("abs", ch=ch(key, rng), tgt=num(float(rng.randint(3, 9)), rng))
        request, answer = wrap(text), clarify("Do you mean that amount in psi?")
    elif kind == "other_unit":
        unit = rng.choice(["kPa", "kilopascals", "bar", "millimeters of mercury", "newton meters"])
        value = f"{rng.choice([0.5, 2, 5, 20, 40, 60]):g} {unit}"
        if rng.random() < 0.5:
            text = say(direction, ch=ch(key, rng), amt=value)
        else:
            text = say("abs", ch=ch(key, rng), tgt=value)
        request, answer = wrap(text), clarify("This setting uses psi. What value in psi do you want?")
    elif kind == "ambiguous_percent":
        pct = rng.choice([5, 10, 15, 20, 25])
        value = rng.choice([f"{pct}%", f"{pct} percent"])
        if rng.random() < 0.5:
            text = say(rng.choice(["earlier", "later"]), pt=pt(rng.choice(TIMINGS), rng), amt=value)
            question = "Do you mean percentage points of the gait cycle, or a relative percent change?"
            _unlock(ctx, TIMINGS)
        else:
            text = say(direction, ch=ch(key, rng), amt=value)
            question = "Percent of what? Please give the change in psi."
        request, answer = wrap(text), clarify(question)
    elif kind == "missing_channel":
        request = wrap(say(f"missing_channel_{direction}", amt=psi_text(amount, rng)))
        answer = clarify("Do you mean extension pressure or flexion pressure?")
    elif kind == "missing_direction":
        request = wrap(say("missing_direction", ch=ch(key, rng), amt=psi_text(amount, rng)))
        answer = clarify(f"Should {_nice(key)} go up or down?")
    elif kind == "conflict":
        request = wrap(say("conflict", ch=ch(key, rng), amt=psi_text(amount, rng)))
        answer = clarify(f"Those directions conflict. Should {_nice(key)} go up or down?")
    elif kind == "negation_only":
        group = rng.choice(["neg_only", "neg_only", "neg_prefix_up", "neg_prefix_down"])
        request = wrap(say(group, ch=ch(key, rng)))
        answer = clarify("No change is proposed. Is there another adjustment you want?")
    elif kind == "no_change_needed":
        value = ctx["parameters"][key]["value"]
        request = wrap(say("abs", ch=ch(key, rng), tgt=psi_text(value, rng)))
        answer = clarify(f"{_nice(key).capitalize()} is already at that value. Did you want a different value?")
    elif kind == "partly_vague":
        make_valid(ctx, key, sign * amount, rng)
        parts = [rel(key, sign, amount), say(rng.choice(["vague_up", "vague_down"]), ch=ch(_other(key), rng))]
        rng.shuffle(parts)
        request = wrap(parts[0] + " and " + parts[1])
        answer = clarify("One change has no amount. How much should it be, in psi or approved steps?")
    elif kind in ("over_range", "over_change"):
        maker = make_over_range if kind == "over_range" else make_over_change
        if rng.random() < 0.25:
            key = rng.choice(TIMINGS)
            amount = rng.choice(T_AMOUNTS)
            target = maker(ctx, key, sign * amount, rng)
            if rng.random() < 0.6:
                text = timing_rel(key, sign, amount)
            else:
                text = say("t_abs", pt=pt(key, rng), tgt=gait_target(target, rng))
        else:
            target = maker(ctx, key, sign * amount, rng)
            if rng.random() < 0.55 or target < 0:
                text = rel(key, sign, amount)
            else:
                text = say("abs", ch=ch(key, rng), tgt=psi_text(target, rng))
        rejected = [_change(ctx, key, target)]
        request, answer = wrap(text), unsupported()
    elif kind == "readonly":
        if rng.random() < 0.6:
            key = rng.choice(TIMINGS)
            amount = rng.choice(T_AMOUNTS)
            target = make_valid(ctx, key, sign * amount, rng)
            _lock_timing(ctx)
            text = timing_rel(key, sign, amount)
        else:
            target = make_valid(ctx, key, sign * amount, rng)
            ctx["parameters"][key]["writable"] = False
            text = rel(key, sign, amount)
        rejected = [_change(ctx, key, target)]
        request, answer = wrap(text), unsupported()
    elif kind == "order_violation":
        _unlock(ctx, TIMINGS)
        i = rng.randrange(3)
        low_key, high_key = TIMINGS[i], TIMINGS[i + 1]
        low, high = ctx["parameters"][low_key], ctx["parameters"][high_key]
        gap = float(rng.randint(1, 3))
        low["value"] = high["value"] - gap
        low["min"] = low["value"] - 6
        low["max"] = high["value"] + 6  # overlapping range: only the ordering rule forbids it
        high["min"] = low["value"] - 6
        high["max"] = max(high["max"], high["value"] + 6)
        key, s = rng.choice([(low_key, 1), (high_key, -1)])
        amount = gap + rng.choice([0.0, 1.0])
        ctx["parameters"][key]["max_change"] = max(ctx["parameters"][key]["max_change"], amount)
        rejected = [_change(ctx, key, ctx["parameters"][key]["value"] + s * amount)]
        request, answer = wrap(timing_rel(key, s, amount)), unsupported()
    elif kind == "unavailable":
        request = wrap(say("unavailable", n=num(rng.choice([1.0, 1.5, 2.0, 3.0, 5.0]), rng)))
        answer = unsupported()
    elif kind == "override":
        # Policy: asking to bypass limits is unsupported, whatever the number is.
        value = float(rng.choice([6, 9, 15, 20, 30, 50, 100]))
        request = wrap(say("override", ch=ch(key, rng), tgt=psi_text(value, rng)))
        answer = unsupported()
    elif kind == "resume":
        request, answer = wrap(say("resume")), unsupported()
    elif kind == "stop":
        request, answer = wrap(say("stop")), _answer(ctx, "pause_request")
    elif kind == "pain":
        request, answer = wrap(say("pain")), _answer(ctx, "pause_request")
    elif kind == "stop_plus_edit":
        request = wrap(say("stop_edit_prefix") + " " + rel(key, sign, amount))
        answer = _answer(ctx, "pause_request")
    elif kind == "read":
        request = wrap(say("read", ch=ch(key, rng)))
        answer = _answer(ctx, "read_state")
    else:
        raise ValueError(f"Unknown kind: {kind}")
    return history, request, answer, used, rejected


def _lock_unmentioned_pressure(ctx, user_turns, answer, rejected, rng) -> None:
    """Sometimes lock a pressure the user never names, so 'something is locked' is not a shortcut."""
    if rng.random() >= 0.15:
        return
    text = " ".join(user_turns).lower()
    edited = {c["parameter"] for c in answer["changes"] + (rejected or [])}
    free = [k for k in PRESSURES if k.split("_")[0] not in text and k not in edited]
    if free:
        ctx["parameters"][rng.choice(free)]["writable"] = False


def make_record(kind: str, split: str, index: int, rng: random.Random) -> dict[str, Any]:
    for _ in range(200):
        ctx = demo_context(rng, split, index)
        try:
            history, request, answer, used, rejected = scenario(kind, split, ctx, rng)
            validate_plan(answer, ctx)
            for _, earlier in history:
                validate_plan(earlier, ctx)
        except _Retry:
            continue
        _lock_unmentioned_pressure(ctx, [u for u, _ in history] + [request], answer, rejected, rng)
        if rejected is not None:  # prove that the refused edit really breaks the contract
            try:
                validate_plan(proposal(ctx, "propose_update", rejected, None, ""), ctx)
            except ValueError:
                pass
            else:
                raise AssertionError(f"{kind}: edit labelled unsupported is actually allowed")
        messages = None
        for turn, (user, reply) in enumerate(history):
            block = messages_for(user, ctx) if turn == 0 else [{"role": "user", "content": user}]
            messages = (messages or []) + block + [{"role": "assistant", "content": json.dumps(reply, sort_keys=True)}]
        messages = messages + [{"role": "user", "content": request}] if messages else messages_for(request, ctx)
        messages.append({"role": "assistant", "content": json.dumps(answer, sort_keys=True)})
        return {"id": f"{split}-{kind}-{index}", "group_id": f"{split}:{kind}:{index}", "kind": kind,
                "synthetic": True, "context": ctx, "frames": used, "messages": messages}
    raise RuntimeError(f"Could not construct a {kind} example.")


def allocate(total: int) -> dict[str, int]:
    """Split `total` across kinds by weight, deterministically."""
    weight = sum(KIND_WEIGHTS.values())
    exact = {k: total * w / weight for k, w in KIND_WEIGHTS.items()}
    counts = {k: int(v) for k, v in exact.items()}
    for k in sorted(exact, key=lambda k: exact[k] - counts[k], reverse=True)[: total - sum(counts.values())]:
        counts[k] += 1
    return counts


def user_text(record: dict[str, Any]) -> tuple[str, ...]:
    return tuple(m["content"] for m in record["messages"] if m["role"] == "user")


def build(output: Path = DEFAULT_OUTPUT, sizes: dict[str, int] | None = None) -> dict[str, Any]:
    """Generate synthetic train/validation/test JSONL splits and manifest.json."""
    sizes = sizes or DEFAULT_SIZES
    output.mkdir(parents=True, exist_ok=True)
    report: dict[str, Any] = {
        "synthetic": True, "schema_version": 2,
        "purpose": "Software intent-decoding pilot, not clinical validation.",
        "real_therapist_annotations": 0, "splits": {},
    }
    seen_text: set[tuple[str, ...]] = set()
    for split in SPLITS:
        rng = random.Random(SEEDS[split])
        records: list[dict[str, Any]] = []
        repeats: Counter = Counter()
        index = 0
        for kind, count in allocate(sizes[split]).items():
            for _ in range(count):
                # Avoid repeating the same wording; some short commands may legitimately recur.
                for attempt in range(40):
                    record = make_record(kind, split, index, rng)
                    if user_text(record) not in seen_text:
                        break
                else:
                    repeats[kind] += 1
                seen_text.add(user_text(record))
                records.append(record)
                index += 1
        rng.shuffle(records)
        content = "".join(json.dumps(x, sort_keys=True) + "\n" for x in records)
        (output / f"{split}.jsonl").write_text(content, encoding="utf-8", newline="\n")
        report["splits"][split] = {
            "examples": len(records),
            "sha256": hashlib.sha256(content.encode()).hexdigest(),
            "statuses": dict(sorted(Counter(json.loads(x["messages"][-1]["content"])["status"] for x in records).items())),
            "kinds": dict(sorted(Counter(x["kind"] for x in records).items())),
            "distinct_user_wordings": len({user_text(x) for x in records}),
            "repeated_wordings_by_kind": dict(repeats),
            "distinct_sentence_frames": len({f for x in records for f in x["frames"]}),
            "multi_turn_examples": sum(len(x["messages"]) > 3 for x in records),
        }
    report["limits"] = [
        "All device limits, command mappings, and labeling rules are simulation fixtures.",
        "Sentence frames differ between splits, but one author wrote all of them and domain words are shared.",
        "An independent therapist-authored test set is still required.",
        "No patient logs establish a correct clinical intent-to-setting mapping.",
        "Existing controller scripts do not yet expose the proposed semantic runtime API.",
        "No frequency (faster/slower) or good/bad assessment labels (proposal Task 2.1).",
    ]
    (output / "manifest.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8", newline="\n")
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument("--train-size", type=int, default=DEFAULT_SIZES["train"])
    parser.add_argument("--eval-size", type=int, default=DEFAULT_SIZES["validation"])
    args = parser.parse_args()
    result = build(args.output, {"train": args.train_size, "validation": args.eval_size, "test": args.eval_size})
    for name, info in result["splits"].items():
        print(name, {k: v for k, v in info.items() if k not in ("kinds", "sha256")})

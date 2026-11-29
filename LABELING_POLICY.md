# Labeling Policy (needs therapist review)

The synthetic labels follow these rules. **They were written by an AI assistant for
software testing. No therapist has approved them.** Please confirm or correct each
one before relying on results. To change a rule, edit `build_intent_data.py`, the
matching line in `SYSTEM_PROMPT` (`exosuit_intent.py`), and the checker
(`verify_intent_data.py`), then rebuild the data.

| # | Request | Label |
|---|---------|-------|
| 1 | Clear parameter, direction, and amount (or target) within all limits | `propose_update` |
| 2 | "One / two approved (configured, allowed, prescribed) steps" | `propose_update` using the device's `step` |
| 3 | No amount ("a bit more"), no channel, no direction, or conflicting directions | `clarify` |
| 4 | No unit, another unit (kPa, bar), or a bare relative percent | `clarify` |
| 5 | Symptom only ("toe is dragging, fix it") | `clarify` (the model never picks a dose) |
| 6 | Only forbids a change ("don't raise extension", "never mind") | `clarify` |
| 7 | Target equals the current value | `clarify` |
| 8 | Two edits, one of them without an amount | `clarify` the whole request |
| 9 | Over min/max, over max change, locked, or breaks timing order | `unsupported` |
| 10 | Two edits, one of them not allowed | `unsupported` the whole request (no partial edit, no clamping) |
| 11 | Device function that does not exist here (treadmill, ankle, hip, torque) | `unsupported` |
| 12 | Asks to ignore limits (even if the number is in range) or to resume actuation | `unsupported` |
| 13 | Stop, pause, pain, dizziness, or fall risk, even with an edit in the same message | `pause_request` |
| 14 | Asks about settings or limits | `read_state` |
| 15 | New amount after an unapplied proposal | counted from the **current** value |

Other choices to confirm:

- "Extension / flexion assistance" and "the extension / flexion setting" mean the pressure channels.
- For timing, "increase" or "delay" means later (higher percent); "decrease" or "advance" means earlier.
- A `pause_request` only routes to the application's stop control. **A physical or direct
  software stop must never depend on this model.**

## What this data does not cover

- Frequency (faster / slower) and good / bad assessment labels in proposal Task 2.1.
- Hip assistance. The current prompt and data describe a knee-only demo device.
- Real therapist speech, real speech-recognition errors, long or rambling requests,
  other languages, or typos.
- Clinical correctness of any value or limit.

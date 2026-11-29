# Legacy Q&A Research Assistant Starter Pack

These files belong to an **earlier free-text Q&A / code-explanation starter pack** for answering questions about the `dropbox-code/New_Testing` exosuit scripts.

They are kept separate from `intent_data/` because mixing free-text Q&A examples into the JSON-output intent-proposal training run would teach a conflicting response format (see `../THERAPIST_TRAINING_GUIDE.txt`).

- `system_context.txt` — Prompt context summarizing the `dropbox-code/New_Testing` snapshot.
- `train_seed.jsonl` — 20 free-text Q&A training seed examples.
- `check_questions.json` — 6 development check questions for evaluating Q&A responses.
- `sources.json` — SHA-256 inventory of the referenced `dropbox-code/New_Testing` files.

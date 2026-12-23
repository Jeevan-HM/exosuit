# Phi-4-mini Exosuit Intent Proposal Pipeline

Fine-tunes `microsoft/Phi-4-mini-instruct` (3.8B parameters) with LoRA (NVIDIA CUDA BF16, Apple Silicon MPS, or CPU) to translate therapist natural-language requests and trusted device state into validated JSON parameter proposals.

> **Safety Notice:** All synthetic examples and numeric limits in `intent_data_v2/` are software simulation fixtures, not clinical recommendations. An external validator, therapist approval flow, and real device contract (`real_device_contract.template.json`) are required before any live hardware integration.

## Folder Layout

```text
phi4-exosuit/
├── README.md                              # Project overview and quickstart
├── THERAPIST_TRAINING_GUIDE.txt           # Full setup, training, and clinical data guide
├── VALIDATION.json                        # Snapshot of verified checks
├── real_device_contract.template.json     # Template for real hardware integration
├── requirements.txt                       # Python ML dependencies
├── exosuit_intent.py                      # Shared schema, validator, dataset, and device helpers
├── LABELING_POLICY.md                     # Rules behind every label (needs therapist review)
├── intent_phrases.py                      # Sentence frames, separate for each split
├── build_intent_data.py                   # Regenerate synthetic splits -> intent_data_v2/
├── verify_intent_data.py                  # Re-check labels without the generator
├── train.py                               # Preflight, dataset validation, LoRA training
├── evaluate.py                            # Score base or LoRA-tuned models
├── intent_data_v2/                        # Active dataset (6000 / 900 / 900) & manifest.json
├── intent_data/                           # Previous 800 / 120 / 120 dataset (not used)
├── evaluations/                           # Earlier Phi-3 results (Run-01); Phi-4 files use a phi4- prefix
├── tests/                                 # Automated tests
│   ├── test_intent_contract.py            # Pure-Python contract, data, and scoring tests
│   └── test_training_pipeline.py          # Phi-4-mini tokenizer masking and LoRA training tests
└── legacy_qa_seed/                        # Earlier free-text Q&A starter pack (do not mix)
    ├── README.md
    ├── system_context.txt
    ├── train_seed.jsonl
    ├── check_questions.json
    └── sources.json
```

## Dataset

All examples are **synthetic**; there are 0 therapist annotations. Limits, current
values, and requested amounts vary independently, and validation/test use sentence
frames that never appear in training. See [LABELING_POLICY.md](LABELING_POLICY.md).

```bash
python3 build_intent_data.py        # --train-size N and --eval-size N are optional
python3 verify_intent_data.py       # exits non-zero if words, limits, and labels disagree
```

The checker confirms that labels are consistent with the written rules. It cannot
show that the rules or the wording match what therapists mean. 6000 is a starting
size, not a proven requirement: compare 1500, 3000, and 6000 on validation.

`python3 verify_intent_data.py` also prints a word-matching baseline without any
language model (19% exact on validation, 27% on test; 23% and 28% with `--data intent_data_v3_12k`). A trained model must do far
better than that to be useful.

## Scoring and the limit guard

`evaluate.py` reports `decision_correct` for the raw model and `decision_with_guard`
for the model behind the application's limit guard (`enforce_limits` in
`exosuit_intent.py`). The guard turns a proposed edit that breaks min/max,
max_change, writable, or timing order into an `unsupported` refusal; anything else
that fails validation is still rejected. Limits should be enforced by this
deterministic code, not left to the model. To re-score saved results without a GPU:

```bash
python3 evaluate.py --data intent_data_v2/validation.jsonl --rescore evaluations/phi4-12k-r16-validation.jsonl --output evaluations/phi4-12k-r16-validation-guard.jsonl
```

## Results so far (validation, 900 examples)

| Run | Training data | Raw correct | With guard |
|---|---|---|---|
| `phi4-12k-r16` | `intent_data_12k` | 79.1% | 93.3% |
| `phi4-12k-v3` | `intent_data_v3_12k` | 55.9% | 71.7% |
| `phi4-12k-v3-e8` | `intent_data_v3_12k` | 65.7% | 81.1% |

There is one run per setup, so it is not known how much of the gap is the data and
how much is run-to-run variation. The next runs measure that.

## Next runs: two datasets, two seeds (Windows GPU)

Two training defaults changed after these results:

- `--answer-order status-first`: the model writes `status` before `changes`, so it
  decides whether to propose, ask, or refuse before it writes an edit. The data files
  are unchanged; answers are reordered when loaded. The order is saved with the run and
  `evaluate.py` reads it from there. Older adapters keep their original order.
- `--select-by decision_with_guard`: after each epoch the model answers the whole
  validation set, and the best checkpoint and early stopping use the share correct
  with the limit guard. `--select-by loss` restores the old behaviour.

`intent_data_12k` is the dataset phi4-12k-r16 used (train.jsonl SHA-256 `d8cdf726...`).
It cannot be rebuilt with the current `intent_phrases.py`, so keep that folder.
`intent_data_v3_12k` has train.jsonl SHA-256 `d0715b6d...`.

Short check that the new code runs on the GPU (accuracy will be poor):

```powershell
.\.venv\Scripts\python.exe build_intent_data.py --output intent_data_smoke --train-size 160 --eval-size 40
.\.venv\Scripts\python.exe train.py --data intent_data_smoke --output runs\phi4-smoke-order --epochs 1 --batch-size 16 --gradient-accumulation 1
```

Then the four runs, one after another:

```powershell
foreach ($seed in 42, 43) {
  foreach ($set in "12k", "v3_12k") {
    $run = "phi4-$set-status-s$seed"
    .\.venv\Scripts\python.exe train.py --data "intent_data_$set" --output "runs\$run" --epochs 8 --batch-size 16 --gradient-accumulation 1 --seed $seed
    if ($LASTEXITCODE -ne 0) { continue }
    .\.venv\Scripts\python.exe evaluate.py --data intent_data_v2\validation.jsonl --adapter "runs\$run\adapter" --output "evaluations\$run-validation.jsonl"
  }
}
```

Checkpoints are now chosen on validation accuracy, so validation scores are slightly
optimistic. Keep the test split for one final evaluation of the chosen adapter.

## Quick Start

### 1. Run Pure-Python Tests (No ML Dependencies Required)

```bash
python3 -m unittest tests/test_intent_contract.py -v
```

### 2. macOS Setup (Apple Silicon MPS or CPU)

```bash
python3 -m venv .venv
source .venv/bin/activate
python3 -m pip install --upgrade pip
python3 -m pip install torch
python3 -m pip install -r requirements.txt
```

Verify hardware, dataset, and full test suite:

```bash
python3 train.py --preflight-only
python3 train.py --validate-only
python3 -m unittest discover -s tests -v
```

Phi-4-mini training has not been run on this project yet. First do a short run to
check memory use and time it (160 examples, 1 epoch):

```bash
python3 build_intent_data.py --output intent_data_smoke --train-size 160 --eval-size 40
python3 train.py --data intent_data_smoke --output runs/phi4-smoke --epochs 1 --batch-size 1 --gradient-accumulation 16
```

The full run uses about 37 times as many training examples per epoch, for up to two
epochs. `train.py` cannot resume an interrupted run.

Train and evaluate on Apple Silicon (`--device auto` selects `mps` automatically; `--batch-size 1 --gradient-accumulation 16` lowers memory use, but whether Phi-4-mini fits on your Mac is untested):

```bash
python3 train.py --output runs/phi4-pilot-mac --batch-size 1 --gradient-accumulation 16
python3 evaluate.py --data intent_data_v2/validation.jsonl --adapter runs/phi4-pilot-mac/adapter --output evaluations/phi4-tuned-validation-mac.jsonl
```

If an Apple Silicon Metal kernel error occurs during MPS attention, prefix the command with `PYTORCH_MPS_DISABLE_PREFILL_ATTENTION=1`, or force `--device cpu`. Both `train.py` and `evaluate.py` also accept `--device auto|cuda|mps|cpu` and `--dtype auto|bf16|fp16|fp32`.

### 3. Windows GPU Setup (NVIDIA CUDA)

Needs Git, Python 3.12, and a recent NVIDIA driver. In PowerShell, from this folder
(the tokenizer and then the model download on first use):

```powershell
nvidia-smi
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install --upgrade pip
.\.venv\Scripts\python.exe -m pip install torch==2.14.1 --index-url https://download.pytorch.org/whl/cu130
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe train.py --preflight-only
.\.venv\Scripts\python.exe train.py --validate-only
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
```

Do a short run first (160 examples, 1 epoch) to check memory use and time it:

```powershell
.\.venv\Scripts\python.exe build_intent_data.py --output intent_data_smoke --train-size 160 --eval-size 40
.\.venv\Scripts\python.exe train.py --data intent_data_smoke --output runs/phi4-smoke --epochs 1 --batch-size 8 --gradient-accumulation 2
```

Full training:

```powershell
.\.venv\Scripts\python.exe train.py --output runs/phi4-pilot --batch-size 8 --gradient-accumulation 2
```

Compare base vs. tuned adapter on validation:

```powershell
.\.venv\Scripts\python.exe evaluate.py --data intent_data_v2/validation.jsonl --output evaluations/phi4-base-validation.jsonl
.\.venv\Scripts\python.exe evaluate.py --data intent_data_v2/validation.jsonl --adapter runs/phi4-pilot/adapter --output evaluations/phi4-tuned-validation.jsonl
```

See [THERAPIST_TRAINING_GUIDE.txt](THERAPIST_TRAINING_GUIDE.txt) for full setup instructions, hyperparameter guidance, and requirements for real therapist-annotated data.

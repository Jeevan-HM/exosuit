# Timing the model on an original Jetson Nano

For the 4 GB Jetson Nano Developer Kit (P3450) with JetPack 4.6.x. It runs the model with
llama.cpp b5050, which supports Phi-4-mini and still builds on this board.

## Recommended setup

`exosuit-Q4_0-fast.gguf` on the GPU, desktop closed, with `--guided` answers. Measured on a
P3450 with JetPack 4.6.1 on 27 December 2026, 20 requests with unchanged device settings:

| Setup | Median | Range |
|---|---|---|
| CPU, Q4_K_M, full answers (8 requests, desktop open) | 70 s | 56-74 s |
| GPU, Q4_K_M, full answers (10 requests) | 53 s | 41-143 s |
| GPU, Q4_K_M, short answers | 24 s | 6-39 s |
| GPU, Q4_0-fast, guided answers | **11.4 s** | 5-20 s |

Reading the instructions once at start-up takes 72 s. After a pressure changes, rereading takes
27 s, so an app should start that as soon as the change is applied.

Validation accuracy with the limit guard, 900 examples: 874 (97.1%) guided with Q4_0-fast, 867
with Q4_K_M short answers, 872 for the original model. It missed 3 of 57 pause requests ("hold
everything" twice, and one report of wincing), so stopping must never depend on the model.

## 1. Copy the files (on the Mac, from the repository folder)

Find the address on the Jetson with `hostname -I`, then replace `USER` and `JETSON_IP`:

```bash
ssh USER@JETSON_IP mkdir -p exosuit
scp jetson/*.sh jetson/benchmark.py intent_data_v2/validation.jsonl runs/phi4-12k-status-s42/gguf/exosuit-Q4_0-fast.gguf USER@JETSON_IP:exosuit/
```

## 2. Build llama.cpp (on the Jetson, over SSH)

```bash
cd ~/exosuit
bash setup.sh cpu
```

About 10 minutes. The GPU build takes about 30:

```bash
bash setup.sh gpu
```

If the compiler is killed, memory ran out. Run it again with `JOBS=1 bash setup.sh gpu`.

## 3. Free memory and set full speed

```bash
sudo systemctl isolate multi-user.target
sudo nvpmodel -m 0
sudo jetson_clocks
```

The first command closes the desktop until the next reboot, so use SSH. Full speed needs
the 5V 4A barrel supply; on micro-USB the board may shut down.

## 4. Measure

In one SSH window, start the model and wait for `server is listening`. The first GPU start
takes about 7 minutes.

```bash
bash serve.sh cpu exosuit-Q4_0-fast.gguf
```

In a second window:

```bash
cd ~/exosuit
python3 benchmark.py --data validation.jsonl --scenario cold --limit 3 --output results/cpu-cold.jsonl
python3 benchmark.py --data validation.jsonl --scenario session --guided --limit 20 --output results/cpu-session.jsonl
```

Stop the server with Ctrl+C, start it with `gpu`, and repeat with `gpu-` output names.

- **cold**: all 900 or so prompt tokens are read for every request.
- **session**: the instructions and device context are read once, then only each new request.
  This is what an app would see while the device context stays the same. When a setting
  changes, everything after the first changed value is read again.

If the GPU version runs out of memory, try `UBATCH=64 bash serve.sh gpu exosuit-Q4_0-fast.gguf`.

## 5. Check the answers (on the Mac)

`cold` results can be scored with the same rules as the other evaluations:

```bash
scp 'USER@JETSON_IP:exosuit/results/*' evaluations/jetson/
.venv/bin/python evaluate.py --rescore evaluations/jetson/cpu-cold.jsonl --data intent_data_v2/validation.jsonl --output evaluations/jetson/cpu-cold-scored.jsonl
```

## How the model file was made

The `.gguf` files are too large for Git and are not tracked. To make them again, with
llama.cpp b5050 checked out in `llama.cpp` and its tools built or downloaded:

```bash
python jetson/merge_adapter.py --adapter runs/phi4-12k-status-s42/adapter --output merged
PYTHONPATH=llama.cpp/gguf-py python llama.cpp/convert_hf_to_gguf.py merged --outtype f16 --outfile exosuit-f16.gguf
llama-imatrix -m exosuit-f16.gguf -f calibration.txt -o exosuit.imatrix -c 1024 -b 1024 -ngl 99 --process-output --chunks 100
llama-quantize --imatrix exosuit.imatrix --token-embedding-type q6_K exosuit-f16.gguf exosuit-Q4_0-fast.gguf Q4_0
```

`calibration.txt` holds 4 training conversations of each of the 37 kinds from
`intent_data_12k/train.jsonl`, status first, in the chat format. No validation or test data.

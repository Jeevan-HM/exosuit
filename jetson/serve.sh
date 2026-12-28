#!/usr/bin/env bash
# Start the model on the Jetson.  bash serve.sh cpu|gpu MODEL.gguf
# It listens on this device only. Stop it with Ctrl+C.
set -euo pipefail

MODE="${1:-}"
MODEL="${2:-}"
ROOT="${EXOSUIT_HOME:-$HOME/exosuit}"
if { [ "$MODE" != cpu ] && [ "$MODE" != gpu ]; } || [ ! -f "$MODEL" ]; then
  echo "Usage: bash serve.sh cpu|gpu MODEL.gguf" >&2; exit 2
fi
LAYERS=0
if [ "$MODE" = gpu ]; then
  LAYERS=99
  export LD_LIBRARY_PATH="/usr/local/cuda/lib64${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"
fi
# 1536 tokens holds the longest prompt in the data (1002) plus a 256-token answer.
exec "$ROOT/llama.cpp/build-$MODE/bin/llama-server" -m "$MODEL" --host 127.0.0.1 --port 8080 \
  -c 1536 -np 1 -b 256 -ub "${UBATCH:-128}" -t 4 -ngl "$LAYERS"

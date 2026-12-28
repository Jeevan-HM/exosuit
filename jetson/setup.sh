#!/usr/bin/env bash
# Build llama.cpp b5050 on an original Jetson Nano (P3450, JetPack 4.6.x).
#   bash setup.sh cpu    CPU only, about 10 minutes
#   bash setup.sh gpu    CUDA 10.2, about 30 minutes
# Set JOBS=1 if the compiler is killed for lack of memory.
#
# The source changes for GCC 8 and CUDA 10.2 follow the b5050 guide at
# https://kreier.github.io/llama.cpp-jetson
set -euo pipefail

MODE="${1:-}"
JOBS="${JOBS:-2}"
ROOT="${EXOSUIT_HOME:-$HOME/exosuit}"
TAG=b5050
COMMIT=23106f94ea2bc3da929afb7330655fd5515d08dc
CMAKE_NAME=cmake-3.27.9-linux-aarch64
CMAKE_SHA=11bf3d30697df465cdf43664a9473a586f010c528376a966fd310a3a22082461
CUDA=/usr/local/cuda

if [ "$MODE" != cpu ] && [ "$MODE" != gpu ]; then
  echo "Usage: bash setup.sh cpu|gpu" >&2; exit 2
fi
if [ "$(uname -m)" != aarch64 ]; then
  echo "This script is for the Jetson Nano itself." >&2; exit 1
fi
if [ "$MODE" = gpu ] && [ ! -x "$CUDA/bin/nvcc" ]; then
  echo "CUDA was not found in $CUDA. Is this the JetPack 4.6 image?" >&2; exit 1
fi

mkdir -p "$ROOT"
cd "$ROOT"

echo "== Compiler and tools"
missing=0
for tool in gcc-8 g++-8 git wget make; do command -v "$tool" > /dev/null || missing=1; done
if [ "$missing" = 1 ]; then
  sudo apt-get update
  sudo apt-get install -y build-essential gcc-8 g++-8 git wget
fi
if [ ! -x "$CMAKE_NAME/bin/cmake" ]; then
  wget -O "$CMAKE_NAME.tar.gz" "https://github.com/Kitware/CMake/releases/download/v3.27.9/$CMAKE_NAME.tar.gz"
  echo "$CMAKE_SHA  $CMAKE_NAME.tar.gz" | sha256sum -c -
  tar -xzf "$CMAKE_NAME.tar.gz"
fi
CMAKE="$ROOT/$CMAKE_NAME/bin/cmake"

echo "== llama.cpp $TAG"
if [ ! -d llama.cpp ]; then
  git clone --depth 1 --branch "$TAG" https://github.com/ggml-org/llama.cpp llama.cpp
fi
cd llama.cpp
if [ "$(git rev-parse HEAD)" != "$COMMIT" ]; then
  echo "Unexpected llama.cpp version in $ROOT/llama.cpp" >&2; exit 1
fi

# >>> patches (each one is safe to run twice)
# GCC 8.4 has no vld1q_s8_x4 or vld1q_u8_x4; load the four vectors one by one instead.
for t in s8:int8x16x4_t:int8_t u8:uint8x16x4_t:uint8_t; do
  IFS=: read -r n vector scalar <<< "$t"
  sed -i "s|^#define ggml_vld1q_${n}_x4  vld1q_${n}_x4\$|static inline $vector ggml_vld1q_${n}_x4(const $scalar * p) { $vector r; r.val[0] = vld1q_$n(p); r.val[1] = vld1q_$n(p + 16); r.val[2] = vld1q_$n(p + 32); r.val[3] = vld1q_$n(p + 48); return r; }|" ggml/src/ggml-cpu/ggml-cpu-impl.h
done
# CUDA 10.2 has no constexpr device arrays, no __builtin_assume and no bfloat16.
sed -i 's|^static constexpr __device__ int8_t kvalues_iq4nl|static __device__ int8_t kvalues_iq4nl|' ggml/src/ggml-cuda/common.cuh
for f in fattn-common fattn-vec-f16 fattn-vec-f32; do
  sed -i 's|^    __builtin_assume(tid < D);|    // __builtin_assume(tid < D);|' "ggml/src/ggml-cuda/$f.cuh"
done
# This GPU reads short inputs fastest in groups of 8: 8.3 tokens per second with Q4_0, against
# 2.8 to 5.5 for 16 to 32 tokens at once. Longer inputs keep the normal group size.
sed -i 's|^        const auto & n_ubatch = cparams.n_ubatch;$|        const uint32_t n_ubatch = n_tokens_all <= 64 ? std::min<uint32_t>(8, cparams.n_ubatch) : cparams.n_ubatch;|' src/llama-context.cpp
mkdir -p compat
printf '#pragma once\n#include <cuda_fp16.h>\ntypedef half nv_bfloat16;\n' > compat/cuda_bf16.h
# <<< patches

OPTIONS=(
  -DCMAKE_BUILD_TYPE=Release
  -DCMAKE_C_COMPILER=gcc-8 -DCMAKE_CXX_COMPILER=g++-8
  -DCMAKE_CXX_STANDARD_LIBRARIES=-lstdc++fs
  "-DCMAKE_EXE_LINKER_FLAGS=-Wl,--copy-dt-needed-entries"
  -DGGML_NATIVE=OFF -DGGML_CPU_ARM_ARCH=armv8-a
  -DLLAMA_CURL=OFF -DLLAMA_BUILD_TESTS=OFF
)
if [ "$MODE" = gpu ]; then
  export PATH="$CUDA/bin:$PATH"
  OPTIONS+=(
    -DGGML_CUDA=ON
    "-DCMAKE_CUDA_COMPILER=$CUDA/bin/nvcc" -DCMAKE_CUDA_HOST_COMPILER=g++-8
    -DCMAKE_CUDA_ARCHITECTURES=50
    -DCMAKE_CUDA_STANDARD=14 -DCMAKE_CUDA_STANDARD_REQUIRED=ON
    "-DCMAKE_CUDA_FLAGS=-I$PWD/compat"
  )
fi

echo "== Building ($MODE)"
"$CMAKE" -B "build-$MODE" "${OPTIONS[@]}"
"$CMAKE" --build "build-$MODE" -j "$JOBS" --target llama-server llama-bench
"./build-$MODE/bin/llama-server" --version
echo "Done: $PWD/build-$MODE/bin"

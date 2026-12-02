#!/usr/bin/env bash
# Run inside a GPU allocation with a vLLM-compatible Python environment.
set -euo pipefail

VENUS_MODEL_PATH="${UI_VENUS_MODEL_PATH:?Set UI_VENUS_MODEL_PATH to the downloaded UI-Venus model directory}"
VENUS_PORT="${1:-18075}"
VENUS_PYTHON="${UI_VENUS_PYTHON:-python}"
export PYTHONNOUSERSITE=1
export PYTHONUNBUFFERED=1
export OMP_NUM_THREADS="${OMP_NUM_THREADS:-4}"
# vLLM 0.12's Qwen3-VL MoE vision branch reads this global override as well.
# Auto selection permits TORCH_SDPA for vision and TRITON_ATTN for the decoder.
unset VLLM_ATTENTION_BACKEND

exec "$VENUS_PYTHON" -m vllm.entrypoints.openai.api_server \
  --model "$VENUS_MODEL_PATH" \
  --served-model-name "${UI_VENUS_SERVED_MODEL:-UI-Venus-1.5-30B-A3B}" \
  --host 0.0.0.0 --port "$VENUS_PORT" \
  --dtype half --tensor-parallel-size "${UI_VENUS_TP:-4}" \
  --distributed-executor-backend mp \
  --gpu-memory-utilization 0.90 --max-model-len "${UI_VENUS_MAX_MODEL_LEN:-8192}" \
  --max-num-seqs 1 --safetensors-load-strategy eager \
  --mm-encoder-tp-mode data --mm-encoder-attn-backend TORCH_SDPA \
  --limit-mm-per-prompt '{"image":2,"video":0}' \
  --disable-frontend-multiprocessing --enforce-eager

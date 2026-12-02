#!/usr/bin/env bash
# Run on the allocated GPU node, after activating the model's conda environment.
set -euo pipefail

MODEL_PATH="${AUTOGLM_MODEL_PATH:?Set AUTOGLM_MODEL_PATH to the downloaded AutoGLM model directory}"
MODEL_PORT="${1:-8000}"
export VLLM_ATTENTION_BACKEND=TRITON_ATTN

# GLM uses GPT-J style MRoPE. vLLM 0.12's CUDA MRoPE ignores that style;
# selecting the native rotary implementation avoids silently corrupted output.
exec python -m vllm.entrypoints.openai.api_server \
  --model "$MODEL_PATH" \
  --served-model-name autoglm-phone-9b \
  --host 0.0.0.0 \
  --port "$MODEL_PORT" \
  --dtype half \
  --tensor-parallel-size 1 \
  --gpu-memory-utilization 0.90 \
  --max-model-len 8192 \
  --allowed-local-media-path / \
  --mm-encoder-tp-mode data \
  --mm-encoder-attn-backend TORCH_SDPA \
  --mm_processor_cache_type lru \
  --chat-template-content-format string \
  --limit-mm-per-prompt '{"image":10,"video":0}' \
  --disable-frontend-multiprocessing \
  --enforce-eager \
  --compilation-config '{"custom_ops":["all","-rotary_embedding"]}'

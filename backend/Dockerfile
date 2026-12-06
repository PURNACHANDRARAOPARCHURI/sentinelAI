# syntax=docker/dockerfile:1.7
# Build context = repository root (so ml/ scripts that share features.py are included)
FROM python:3.11-slim AS base
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 PIP_DEFAULT_TIMEOUT=120 PIP_RETRIES=10 \
    HF_HOME=/app/.cache/hf FASTEMBED_CACHE_PATH=/app/.cache/fastembed \
    OMP_NUM_THREADS=1 MKL_NUM_THREADS=1 OPENBLAS_NUM_THREADS=1
# ^ serving scores ONE row per request: OpenMP spawning a thread per HOST core inside a CPU-limited container
#   thrashes (measured: 4 models + SHAP 100 ms -> 1 ms) and blocks the event loop. Concurrency comes from
#   async requests; training sets its thread counts explicitly (ml/train_all.py).
RUN apt-get update && apt-get install -y --no-install-recommends libgomp1 curl \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /app

# Slow / flaky networks: the pip cache is a BuildKit cache mount, so packages already downloaded survive a
# failed build and the next attempt resumes instead of starting from zero. Steps are separate layers.
COPY backend/requirements.txt backend/requirements-guard.txt ./
RUN --mount=type=cache,target=/root/.cache/pip pip install -r requirements.txt
RUN --mount=type=cache,target=/root/.cache/pip python -m spacy download en_core_web_sm

# LLM Guard pulls torch (~200 MB). Optional: without it the guardrails use built-in scanners with the
# same rules (banned substrings, long digit runs). WITH_LLM_GUARD=0 for small images / slow networks.
ARG WITH_LLM_GUARD=1
RUN --mount=type=cache,target=/root/.cache/pip if [ "$WITH_LLM_GUARD" = "1" ]; then \
      pip install torch --index-url https://download.pytorch.org/whl/cpu && \
      pip install -r requirements-guard.txt ; fi

# Pre-download embedding models so the first request is not slow. The BM25 sparse model is always used;
# the stock dense model is skipped when the fine-tuned one is mounted (PRELOAD_STOCK_EMBEDDER=0).
ARG PRELOAD_STOCK_EMBEDDER=1
RUN python -c "from fastembed import SparseTextEmbedding; SparseTextEmbedding('Qdrant/bm25')" \
 && if [ "$PRELOAD_STOCK_EMBEDDER" = "1" ]; then \
      python -c "from fastembed import TextEmbedding; TextEmbedding('BAAI/bge-small-en-v1.5')" ; fi

COPY backend/ /app/
COPY ml/ /app/ml/
RUN useradd -u 10001 -m sentinel && mkdir -p /app/artifacts /app/data /app/.cache \
    && chown -R sentinel /app
USER sentinel
EXPOSE 8000
CMD ["gunicorn", "app.main:app", "-k", "uvicorn.workers.UvicornWorker", "--workers", "1", "--bind", "0.0.0.0:8000"]

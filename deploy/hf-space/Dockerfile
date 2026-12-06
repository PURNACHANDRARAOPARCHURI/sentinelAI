# Hugging Face Space (Docker SDK) - API-only fallback on the free CPU tier.
# Uses the MANAGED data layer (Neon / Upstash / Qdrant Cloud) from Space secrets; no local LLM (LLM_PROVIDER=none).
# Spaces route traffic to port 7860 and run containers as uid 1000.
FROM python:3.11-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 \
    DATA_BACKEND=managed LLM_PROVIDER=none HF_HOME=/home/user/.cache/hf FASTEMBED_CACHE_PATH=/home/user/.cache/fastembed
RUN apt-get update && apt-get install -y --no-install-recommends libgomp1 && rm -rf /var/lib/apt/lists/* \
 && useradd -m -u 1000 user
WORKDIR /home/user/app
COPY backend/requirements.txt .
RUN pip install -r requirements.txt && python -m spacy download en_core_web_sm
COPY --chown=user backend/ ./
COPY --chown=user ml/ ./ml/
USER user
RUN python -c "from fastembed import TextEmbedding, SparseTextEmbedding; TextEmbedding('BAAI/bge-small-en-v1.5'); SparseTextEmbedding('Qdrant/bm25')"
EXPOSE 7860
# Migrations run against NEON_DIRECT_URL on start (best effort), then a single worker (in-process SSE broadcaster).
CMD ["sh", "-c", "python -m app.scripts.wait_and_migrate; exec gunicorn app.main:app -k uvicorn.workers.UvicornWorker --workers 1 --bind 0.0.0.0:7860 --timeout 60"]

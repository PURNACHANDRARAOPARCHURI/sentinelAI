# SentinelAI public demo - Hugging Face Space (Docker SDK, free CPU tier).
#
# One container, one port (7860): the React build and the FastAPI app served by
# app.scripts.dev_server + app.scripts.demo_site, on the in-memory data layer
# (SQLite + fakeredis + local Qdrant), seeded with synthetic demo data on every start.
# No accounts, no external services, no real SMS/e-mail: OTPs show up at /demo-inbox.
# Explanations are templated (LLM_PROVIDER=none): there is no room for the 4B LLM on the free tier.
#
# Published by deploy/demo/publish_space.py, which copies this file to the Space root
# together with the trained bundle from artifacts/ (not in git).

FROM node:20-slim AS web
WORKDIR /web
COPY frontend/package.json frontend/package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY frontend/ ./
RUN npm run build

FROM python:3.11-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 \
    DATA_BACKEND=memory LLM_PROVIDER=none HOST=0.0.0.0 PORT=7860 DEV_SEED_ROWS=5000 \
    FRONTEND_DIR=/home/user/app/web PYTHONPATH=/home/user/app:/home/user/app/backend \
    EMBED_MODEL_DIR=/home/user/app/artifacts/embed/sentinel-bge-small \
    HF_HOME=/home/user/.cache/hf FASTEMBED_CACHE_PATH=/home/user/.cache/fastembed
RUN apt-get update && apt-get install -y --no-install-recommends libgomp1 \
 && rm -rf /var/lib/apt/lists/* \
 && useradd -m -u 1000 user && mkdir -p /home/user/app && chown user:user /home/user/app
WORKDIR /home/user/app
COPY backend/requirements.txt backend/requirements.txt
RUN pip install -r backend/requirements.txt fakeredis==2.26.2 aiosqlite==0.20.0 \
 && python -m spacy download en_core_web_sm
COPY --chown=user backend/ backend/
COPY --chown=user ml/ ml/
COPY --chown=user artifacts/ artifacts/
COPY --chown=user --from=web /web/dist web/
USER user
# BM25 sparse model for hybrid RAG search (the dense embedder ships in artifacts/embed)
RUN python -c "from fastembed import SparseTextEmbedding; SparseTextEmbedding('Qdrant/bm25')"
EXPOSE 7860
# A fresh random JWT secret on every start: sessions never outlive the in-memory data anyway.
CMD ["sh", "-c", "JWT_SECRET=$(python -c 'import secrets; print(secrets.token_hex(32))') exec python -m app.scripts.dev_server"]

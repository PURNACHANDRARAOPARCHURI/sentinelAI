# SentinelAI public demo: one container, one port.
#
# The React build and the FastAPI app are served together by app.scripts.dev_server + app.scripts.demo_site,
# on the in-memory data layer (SQLite + fakeredis + local Qdrant), seeded with synthetic data on every start.
# No accounts, no external services, no real SMS/e-mail: OTPs show up at /demo-inbox.
# Explanations are templated (LLM_PROVIDER=none): the 4B LLM does not fit a free instance.
#
# Built from the repo root:  docker build -f deploy/demo/Dockerfile .
# Used by render.yaml (Render free web service) and deploy/demo/publish_space.py (Hugging Face Space).
# The model bundle is trained during the build (`train_all --fast`), so nothing outside git is needed.

FROM node:20-slim AS web
WORKDIR /web
COPY frontend/package.json frontend/package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY frontend/ ./
RUN npm run build

FROM python:3.11-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 \
    DATA_BACKEND=memory LLM_PROVIDER=none HOST=0.0.0.0 PORT=7860 DEV_SEED_ROWS=2000 \
    FRONTEND_DIR=/home/user/app/web PYTHONPATH=/home/user/app:/home/user/app/backend \
    LOKY_MAX_CPU_COUNT=1 OMP_NUM_THREADS=1 \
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
USER user
# embedders for RAG (dense + BM25), then the bootstrap model bundle on the built-in INR simulator
RUN python -c "from fastembed import TextEmbedding, SparseTextEmbedding; TextEmbedding('BAAI/bge-small-en-v1.5'); SparseTextEmbedding('Qdrant/bm25')" \
 && OMP_NUM_THREADS=4 LOKY_MAX_CPU_COUNT=4 python -m ml.train_all --dataset synth_upi --fast
COPY --chown=user --from=web /web/dist web/
EXPOSE 7860
# A fresh random JWT secret on every start: sessions never outlive the in-memory data anyway.
CMD ["sh", "-c", "JWT_SECRET=$(python -c 'import secrets; print(secrets.token_hex(32))') exec python -m app.scripts.dev_server"]

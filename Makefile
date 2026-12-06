SHELL := /bin/bash
COMPOSE        ?= docker compose
SELFHOST       := $(COMPOSE) --env-file .env.selfhost --profile selfhost
RUN_API        := $(COMPOSE) run --rm api
RUN_API_SH     := $(SELFHOST) run --rm api

.PHONY: help up down selfhost selfhost-down obs migrate seed seed-selfhost train train-full kaggle-zip reembed finetune-data \
        ingest test test-backend test-frontend e2e lint fmt chaos logs ps

help:
	@grep -E '^[a-zA-Z_-]+:.*?## ' $(MAKEFILE_LIST) | awk 'BEGIN{FS=":.*?## "}{printf "  %-16s %s\n",$$1,$$2}'

up: ## Start managed mode (Neon + Upstash + Qdrant Cloud from .env)
	$(COMPOSE) up -d --build

down: ## Stop managed mode
	$(COMPOSE) down

selfhost: ## Start fully offline mode (postgres + valkey + qdrant containers)
	$(SELFHOST) up -d --build

selfhost-down:
	$(SELFHOST) down

obs: ## Start Langfuse as well
	$(COMPOSE) --profile obs up -d

migrate: ## Run Alembic migrations against the DIRECT url
	$(RUN_API) alembic upgrade head

seed: ## Bootstrap models + seed demo data (5k txns, mule ring, users, policies)
	$(RUN_API) python -m app.scripts.bootstrap

seed-selfhost:
	$(RUN_API_SH) python -m app.scripts.bootstrap

train: ## Train bootstrap models on synth_upi data (CPU, ~2-4 min)
	$(RUN_API) python -m ml.train_all --dataset synth_upi --fast

train-full: ## Full training on downloaded Parquet datasets (see ml/README.md)
	cd ml && python -m ml.train_all --dataset all

kaggle-zip: ## Package code for Kaggle -> dist/sentinelai-code.zip (upload as dataset 'sentinelai-code')
	python ml/kaggle/make_code_zip.py

reembed: ## Re-embed policies + case memory with the current embedder (after setting EMBED_MODEL_DIR)
	$(RUN_API) python -m ml.scripts.reembed

finetune-data: ## Preview the LLM fine-tune dataset locally (training itself runs on Kaggle GPU)
	python -m ml.finetune.llm_data --out data/finetune/llm --train 300 --test 60 --customers 800 --days 15

ingest: ## Chunk + embed + upsert the RAG policy corpus into Qdrant
	$(RUN_API) python -m ml.scripts.ingest_policies

test: test-backend test-frontend ## Run all unit tests

test-backend:
	cd backend && python -m pytest -q

test-frontend:
	cd frontend && npm ci && npm run lint && npm run test --if-present

e2e: ## Playwright smoke test (/check -> /result) against a running stack
	cd frontend && npx playwright test

chaos: ## Chaos tests: stop Neon/Redis/Qdrant/LLM one at a time (selfhost stack)
	cd backend && CHAOS=1 python -m pytest -q tests/chaos

lint:
	cd backend && ruff check . && mypy app
	cd frontend && npm run lint

fmt:
	cd backend && ruff format . && ruff check --fix .
	cd frontend && npx prettier --write src

logs:
	$(COMPOSE) logs -f --tail=100 api outbox-worker graph-worker scheduler

ps:
	$(COMPOSE) ps

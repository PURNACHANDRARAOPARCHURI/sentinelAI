# SentinelAI

Multi-layer AI fraud detection for Indian banking payments (UPI, IMPS, NEFT, RTGS). It runs entirely on free tiers and open-source software.

Designed and built by **[Purna Chandra Rao Parchuri](https://github.com/PURNACHANDRARAOPARCHURI)**.

[![Deploy to Render](https://render.com/images/deploy-to-render-button.svg)](https://render.com/deploy?repo=https://github.com/PURNACHANDRARAOPARCHURI/SentinelAI)

## Live demo
The whole app (website + API + models) runs as one free Render web service. Click **Deploy to Render** above to start a copy in one click; the first build takes about 15 minutes. Details: [Render: the live demo](#render-the-live-demo-free).

Log in with one of the demo accounts (password `Sentinel@123`):

| Role | Login | What to try |
|---|---|---|
| Customer | `customer@sentinel.demo` | From account `SB0000000000`, send Rs.850 by UPI to the merchant `MR0000000001`: approved in milliseconds. Then send Rs.2,500 to the mule account `MU0000000000`: flagged for review, with the network-graph reason. Larger or unusual payments get an OTP step-up or go to review, depending on the risk score. |
| Analyst | `analyst@sentinel.demo` | Review queue, case details, fraud-ring graph; confirm fraud, mark legitimate or escalate |
| Admin | `admin@sentinel.demo` | Monitoring, rules, audit log |

About the demo:
- **No real SMS or e-mail is sent.** One-time passwords appear at `/demo-inbox` on the same site.
- **It runs on Render's free plan (0.1 CPU, 512 MB RAM).** Data is synthetic and in memory, and resets whenever the service restarts. After 15 minutes without visitors the service sleeps, and the next visit takes a minute or two to wake it. Decisions are also slower than in the [latency budget](#latency-budget), which was measured on a normal CPU.
- **Explanations are templated.** The local LLM doesn't fit the free tier, so explanations come from SHAP and the agents' reasons instead of the LLM.
- **Never enter real personal or banking details.**

> **Read this first.** SentinelAI is a demonstration system. All bundled data is synthetic or anonymised public benchmark data. Metrics measured on synthetic datasets (synth_upi, PaySim, Sparkov, SAML-D, IBM AML) **do not show real-world fraud-detection accuracy**. Before any production use with real payment data, read [Data residency](#data-residency-and-compliance).

![SentinelAI: multi-layer AI agent system for banking fraud detection](docs/images/sentinelai-architecture.jpg)

*System blueprint: the 13 layers, from the web UI through ML models, parallel agents, guardrails and the decision engine to execution, storage and monitoring, with the model-training pipeline on the right. A few components on the blueprint were replaced during the build; see [Blueprint vs. implementation](#blueprint-vs-implementation). For the step-by-step path of one payment, see [How a transaction flows](#how-a-transaction-flows).*

---

## Contents
1. [Live demo](#live-demo)
2. [What it does](#what-it-does)
3. [How a transaction flows](#how-a-transaction-flows)
4. [Architecture](#architecture)
5. [Quick start](#quick-start) (no accounts / offline / managed free tier)
6. [Setting up the free accounts](#setting-up-the-free-accounts)
7. [Training models (Kaggle)](#training-models)
8. [Deploying for free (Oracle Cloud Always Free)](#deploying-for-free)
9. [Degraded modes](#degraded-modes)
10. [Latency budget](#latency-budget)
11. [Security](#security)
12. [Testing](#testing)
13. [Project layout](#project-layout)
14. [Troubleshooting](#troubleshooting)
15. [Data residency and compliance](#data-residency-and-compliance)
16. [Status: what is verified](#status-what-is-verified)

---

## What it does
For every payment the API returns a decision, normally in well under a second and always within the 5 s hard limit:

| Score | Decision | What happens |
|---|---|---|
| < 0.3 | **Approve** | executed right away (fast path, no agents, no LLM) |
| 0.3 – 0.7 | **Step-up OTP** | executed after the customer enters the OTP |
| ≥ 0.7 | **Flag for review** | held for an analyst: Confirm fraud / Mark legitimate / Escalate |

The thresholds are chosen by **expected cost in Rs.** (fraud loss vs OTP friction vs analyst time) and stored in settings.

The final score always comes from a **stacking model, never from the LLM**. The LLM (local Qwen3-4B) only writes the explanation afterwards. Its output is guardrail-checked and streamed to the browser over server-sent events (SSE).

### Detection layers
1. **Features** (`backend/app/features/features.py`): amount z-score, velocity, new receiver/device/location, balance-error features, time of day (IST), account age. The **same module is used by training and serving**.
2. **ML models**: XGBoost, LightGBM and CatBoost (isotonic-calibrated) plus ECOD anomaly detection. SHAP top-3 reasons.
3. **Hard rules**: blacklists, velocity limits, amount caps (cached in Redis with a version key).
4. **Four agents in parallel (LangGraph, 800 ms timeout each):**
   - **Behavioral**: rolling profile.
   - **Context**: type, time and distance.
   - **RAG evidence**: Qdrant hybrid search (dense + BM25, RRF) over RBI/NPCI/FIU/FATF summaries and past labelled cases.
   - **Network graph**: mule rings, fan-in/fan-out, 3-cycles, hops to blacklisted accounts, PageRank, offline GNN score.
5. **Stacker v2**: combines everything, weighted by each agent's confidence. A timed-out agent contributes nothing.

---

## How a transaction flows

![How a transaction flows through SentinelAI](docs/images/transaction-flow.svg)

What happens to one payment, in order. The code for steps 3–8 is in [backend/app/services/pipeline.py](backend/app/services/pipeline.py).

| # | Step | What happens | Code |
|---|---|---|---|
| 1 | **Submit** | The customer enters amount, type (UPI / IMPS / NEFT / RTGS), sender, receiver, and optionally location and device. | [frontend/src/pages/Check.tsx](frontend/src/pages/Check.tsx) |
| 2 | **Gateway** | Caddy terminates HTTPS. FastAPI `POST /v1/transactions/check` checks the JWT and role, applies the rate limit and validates the input. If the same `client_txn_id` is retried, the API returns the earlier answer. | [infra/caddy/Caddyfile](infra/caddy/Caddyfile), [routes_txn.py](backend/app/api/routes_txn.py), [security.py](backend/app/core/security.py) |
| 3 | **Features** | One Redis pipeline fetches the sender profile, velocity, graph features and config version, falling back to Postgres. Features are built by the same module that training uses. | [feature_store.py](backend/app/services/feature_store.py), [features.py](backend/app/features/features.py) |
| 4 | **ML models** | XGBoost, LightGBM and CatBoost (calibrated) plus the ECOD anomaly score; SHAP gives the top-3 reasons. | [bundle.py](backend/app/scoring/bundle.py) |
| 5 | **Rules + stacker v1** | Hard rules (blacklists, velocity limits, amount caps) and stacker v1 give the initial risk score. | [rules.py](backend/app/scoring/rules.py) |
| ◆ | **Fast path?** | Score < 0.3, rules approve and no risky counterparty: skip the agents and go straight to the decision (~15–20 ms). | [pipeline.py](backend/app/services/pipeline.py) |
| 6 | **Agents** | Otherwise four LangGraph agents run in parallel, each with an 800 ms timeout: behavioral, context, RAG evidence (Qdrant) and network graph. Each returns a score, a confidence and a reason. | [agents/](backend/app/agents/) |
| 7 | **Aggregate + guardrails** | Stacker v2 weights the agents by confidence (a timed-out agent gets no vote), then guardrails mask PII and validate the agent output. | [guard.py](backend/app/guardrails/guard.py) |
| 8 | **Decision** | The final score comes from the stacker, never from the LLM. **< 0.3 Approve** → executed · **0.3–0.7 Step-up OTP** → executed after the OTP · **≥ 0.7 Flag for review** → held for an analyst (Confirm fraud / Mark legitimate / Escalate). | [decision.py](backend/app/scoring/decision.py) |
| 9 | **Respond, then background work** | The decision goes back to the browser first. Afterwards: the LLM explanation streams over SSE, the outbox worker writes to Postgres (debit with `FOR UPDATE`, idempotent), and notifications and the live staff feed update. | [outbox.py](backend/app/services/outbox.py), [outbox_worker.py](backend/app/workers/outbox_worker.py), [explain.py](backend/app/llm/explain.py) |

### Blueprint vs. implementation
The blueprint at the top of this page is the original design. These parts were changed during the build, mostly to keep everything open-source and free-tier:

| Blueprint | Implemented as |
|---|---|
| XGBoost + Isolation Forest | XGBoost + LightGBM + CatBoost (calibrated) + ECOD anomaly detection |
| Frontend on Vercel | React app served behind Caddy (Docker, Oracle Cloud Always Free) |
| Transaction-context agent (DistilBERT), summarization agent (BART) | Context agent (LightGBM on type, time and distance) and a **network-graph agent** (mule rings); summaries come from the LLM explainer |
| NVIDIA NeMo Guardrails | Built-in guardrails: JSON schema, regex + Presidio PII masking, LLM Guard scanners, explanation-vs-evidence check |
| Qwen2.5-1.5B / Phi-3 Mini / Gemma 2B as final decision LLM | Qwen3-4B-Instruct (local, llama.cpp) writes the **explanation only**; the stacker makes the decision |
| LangSmith, DeepEval | Langfuse (LLM traces), Prometheus + Grafana, Loki, Evidently (drift), Ragas (RAG evaluation) |
| MinIO | `artifacts/` folder locally, or a private Hugging Face Hub repo |

---

## Architecture

```
 Browser (React) --HTTPS--> Caddy --> FastAPI (single instance)
                                        | 1 Redis pipeline (6 cmds): features, graph feats, cfg version, velocity
                                        | ML ensemble + rules + stacker v1 ---(< 0.3)--> APPROVE
                                        | LangGraph agents (parallel) -> stacker v2 -> decision
                                        | 1 Redis pipeline (2 cmds): profile write + XADD stream:outbox
                                        '--> response  (decision before persistence)
            async: LLM explanation (SSE) | OTP | outbox-worker -> Neon (FOR UPDATE debit) -> notify (MailHog)
   graph-worker (60 s, only when new edges) -> account_graph_features + gfeat:{acct}
   scheduler: Qdrant keep-alive, Neon demo warm-up, Upstash 80% alert, 90-day retention, drift, retraining
```

| Concern | Managed (default) | Self-host profile |
|---|---|---|
| System of record | Neon serverless Postgres (free) | `postgres:16` |
| Vectors | Qdrant Cloud (free 1 GB) | `qdrant/qdrant` |
| Hot store / outbox | Upstash Redis (free) | `valkey/valkey` |
| Models | private Hugging Face Hub repo | local `artifacts/` |

Every service sits behind an adapter interface (`backend/app/adapters/ports.py`), chosen by `DATA_BACKEND=managed|selfhost|memory`. The design principles (ports & adapters, idempotency, bulkheads, cost-aware use of the free tiers) are in [docs/DESIGN.md](docs/DESIGN.md).

---

## Quick start

### A. No accounts, no Docker (fastest way to see it)
Needs Python 3.11+ and Node 20+.
```bash
cd backend && python -m venv .venv && .venv/Scripts/activate      # Linux/macOS: source .venv/bin/activate
pip install -r requirements-dev.txt && cd ..
PYTHONPATH=".:backend" python -m ml.train_all --dataset synth_upi --fast   # ~1-2 min, creates artifacts/models
PYTHONPATH=".:backend" python -m app.scripts.dev_server                    # API on :8000, in-memory + seeded
# second terminal
cd frontend && npm install && npm run dev                                 # http://localhost:5173
```
(On Windows use `;` instead of `:` in `PYTHONPATH`.)

Log in as `customer@sentinel.demo` / `Sentinel@123`. Try:
- **Normal payment:** Rs.850 to `MR0000000001`. Approved, status changes to COMPLETED.
- **Mule:** Rs.2,500 to `MU0000000000` (the seeded mule account). Flagged for review, with the network agent reason "1 hop from a blacklisted account; fan-in ...; pass-through ...".
- **OTP step-up:** a UPI payment above Rs.1,00,000 triggers it. The mock OTP is printed in the server log (`mock_otp_issued`).

Then log in as `analyst@sentinel.demo` to see the queue and the ring graph, or as `admin@sentinel.demo` for monitoring, rules and the audit log.

### B. Fully offline with Docker (`selfhost` profile)
```bash
make selfhost        # postgres + valkey + qdrant + api + workers + llama.cpp + observability
make seed-selfhost   # migrate, train bootstrap models if missing, seed demo data
open https://localhost        # accept Caddy's local certificate
```

### C. Managed free tier (`docker compose up`)
```bash
cp .env.example .env     # fill in the free accounts (next section)
make up
make seed
```
Other URLs: Grafana `https://localhost/grafana`, MailHog `http://127.0.0.1:8025`, API docs `https://localhost/api/docs`.

---

## Setting up the free accounts
All are free plans; no credit card is needed for any of them (check current terms on each site). **Create all of them in the same region as your VM.** Each cross-region hop adds 100–250 ms. For India, pick AWS `ap-south-1` (Mumbai) where offered, otherwise the nearest region (often Singapore).

| Service | Steps | `.env` keys |
|---|---|---|
| **Neon** | neon.tech → New project → region → database `sentinel`. Copy **both** connection strings: *Direct* and *Pooled* (the host contains `-pooler`). Change the scheme to `postgresql+asyncpg://`. TLS is enforced by the app. | `NEON_DIRECT_URL`, `NEON_POOLED_URL` |
| **Upstash** | upstash.com → Redis → Create database (TLS on) → copy the `rediss://` URL. Free tier ≈ 500k commands/month. SentinelAI uses ≤ 8 per transaction and alerts at 80%. | `UPSTASH_REDIS_URL` |
| **Qdrant Cloud** | cloud.qdrant.io → Free cluster (1 GB) → copy the URL and API key. Free clusters pause when idle; the scheduler pings daily. | `QDRANT_URL`, `QDRANT_API_KEY` |
| **Hugging Face** | huggingface.co → Settings → Access tokens (write) → create a **private** model repo, e.g. `you/sentinelai-models`. | `HF_TOKEN`, `HF_MODEL_REPO` |

**Least-privilege roles.** Migrations try to create the `sentinel_app` and `sentinel_readonly` roles. If your Neon plan doesn't allow that from SQL, create them in the Neon console, then:
```sql
GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO sentinel_app;
REVOKE UPDATE, DELETE, TRUNCATE ON audit_log FROM sentinel_app;
```
The audit log is also protected by a trigger that blocks UPDATE, DELETE and TRUNCATE for every role.

**LLM.** The default is `unsloth/Qwen3-4B-Instruct-2507-GGUF`, file `Qwen3-4B-Instruct-2507-Q4_K_M.gguf` (non-thinking instruct model, ~2.5 GB, downloaded on first start). If a Qwen3.5-4B GGUF is available on the Hub, set `LLM_HF_REPO`, `LLM_HF_FILE` and `LLM_MODEL` to it (check the repo first). For speed, use a 1.5B model (see `.env.example`). `LLM_PROVIDER=remote` points to any OpenAI-compatible endpoint serving an **open-weight** model on a free tier; only masked, PII-free context is sent. `LLM_PROVIDER=none` uses templated explanations.

---

## Training models
The API works before any training: it uses a clearly flagged heuristic bundle (`degraded: models:heuristic`). `make seed` trains a bootstrap bundle on the built-in INR simulator in about 2 minutes on CPU.

For the full benchmark suite, use the free **Kaggle notebook**. You never share your Kaggle account; you run it yourself:
1. Run `make kaggle-zip`, then upload `dist/sentinelai-code.zip` as a *private* Kaggle dataset named `sentinelai-code`.
2. Import `ml/kaggle/sentinelai_train.ipynb`, attach the datasets listed in its first cell, and Run All.
3. Download `artifacts.zip` from the notebook's Output tab and unzip it into the repo root. Then `docker compose restart api`.

Methodology, dataset list, targets and how results are reported: [ml/README.md](ml/README.md). Bootstrap results on synth_upi (synthetic, time-based holdout): final stack PR-AUC ≈ 0.99, and graph features add measurable lift over a no-graph baseline. These figures say nothing about real-world performance.

### Fine-tuning the Hugging Face models (optional, Kaggle GPU)
`ml/kaggle/sentinelai_finetune.ipynb` (GPU T4, about 60-90 min) fine-tunes the two pretrained models the app serves:

| Model | Used by | Method | Gate (otherwise keep the stock model) |
|---|---|---|---|
| `BAAI/bge-small-en-v1.5` → `sentinel-bge-small` | RAG agent (policy search, case memory) | scenario-labelled triplets, exported to ONNX | RAG-signal PR-AUC and policy recall@5 must not regress |
| `Qwen3-4B-Instruct-2507` → `sentinel-qwen3-4b` (GGUF Q4_K_M) | explanations (never decides) | QLoRA on production prompts; targets pass the production guardrails | guardrail pass-rate and decision consistency must not regress |

Training data comes from the app's own code (simulator → features → agents → stacker → `build_context`), and evaluation runs on a different simulator seed. Code: [ml/finetune/](ml/finetune/). To use the results:
1. Unzip `finetuned.zip` into the repo root, and put the `.gguf` in `artifacts/llm/`.
2. In `.env`, set `EMBED_MODEL_DIR=/app/artifacts/embed/sentinel-bge-small` and `LLM_LOCAL_GGUF=<file>.gguf`.
3. Run `make reembed && make train` (re-embed Qdrant, then recalibrate the RAG model on the new vectors), then `docker compose up -d`.

The app falls back to the stock models if either fine-tuned file is missing or fails to load, and it logs `embedder_bundle_mismatch` if the bundle was trained with a different embedder.

---

## Deploying for free
### Oracle Cloud Always Free (recommended: Ampere A1, 4 OCPU / 24 GB, ARM)
1. Create a VM: *Compute → Instances → Create*, image Ubuntu 22.04 (aarch64), shape `VM.Standard.A1.Flex` with 4 OCPU / 24 GB. Use the region closest to your Neon/Upstash/Qdrant region.
2. Networking: add ingress rules for TCP 80 and 443 in the VCN security list, then on the VM:
   `sudo iptables -I INPUT -p tcp -m multiport --dports 80,443 -j ACCEPT && sudo netfilter-persistent save`
3. Install Docker:
   `curl -fsSL https://get.docker.com | sh && sudo usermod -aG docker $USER` (then log out and back in).
4. Run `git clone <your repo> && cd sentinelai && cp .env.example .env`, fill in `.env`, and set `PUBLIC_HOSTNAME` to your domain. A free DuckDNS subdomain works; Caddy then gets a real HTTPS certificate automatically.
5. Run `make up && make seed`.

All images used are multi-arch (amd64/arm64). Re-check the llama.cpp server image tag if a pull fails on ARM.

### Render: the live demo (free)
The [live demo](#live-demo) is one Docker container ([deploy/demo/Dockerfile](deploy/demo/Dockerfile)): the React build and the API on one port, on the in-memory data layer, seeded with synthetic data on start. The model bundle is trained during the image build, so nothing outside git is needed. [render.yaml](render.yaml) describes it as a free Render web service:
1. Click **Deploy to Render** at the top of this page (or *New → Blueprint* in the Render dashboard and pick this repository).
2. Approve the blueprint. The first build takes about 15 minutes; after that, every push to `main` redeploys automatically.

The same image runs as a Hugging Face Docker Space (`hf auth login`, then `python deploy/demo/publish_space.py`), but Hugging Face now requires a PRO subscription for Docker Spaces.

### Hugging Face Space (API-only fallback)
A free CPU Space can run the API container alone, using the managed Neon, Upstash and Qdrant:
- New Space → **Docker** → push this repo with `deploy/hf-space/Dockerfile` as the Space's `Dockerfile`.
- Add `.env` values as Space **secrets**.
- Set `LLM_PROVIDER=none` (no room for the local LLM).

Workers don't run on a Space. Run the outbox worker elsewhere, or accept that persistence happens through the API's direct-write fallback.

**Never use** Vercel, LangSmith, NVIDIA NeMo or any paid API: the project is designed around free tiers only, and CI checks for references to these services.

---

## Degraded modes
| Down | The decision still returns (< 5 s) with | Data safety |
|---|---|---|
| Redis / Upstash | features from Neon, velocity skipped, `degraded: ["redis"]` | direct Neon write; disk spool if Neon is also down |
| Qdrant | RAG agent neutral (confidence 0, "evidence unavailable"), `["qdrant"]` | – |
| Neon | normal decision, `["neon"]` once the health probe notices | outbox keeps everything; the worker drains with retries and idempotency |
| LLM | templated explanation from SHAP + agent reasons, `["llm"]` | – |
| An agent > 800 ms | neutral score, `timed_out: true`, `["agent:<name>"]` | – |

Each external call has a timeout and a circuit breaker: Redis 150 ms, Qdrant 600 ms, Neon 2 s, LLM 20 s.

---

## Latency budget
Per-stage timings come back in every response (`latency_ms`) and are exported as Prometheus histograms (`sentinel_stage_seconds`).

| Stage | Budget | Measured locally (in-memory, trained bundle) |
|---|---|---|
| ML models + SHAP + both stackers | 50 ms | ~11 ms p50 / 15 ms p95 |
| Fast-path decision, end to end | < 0.5 s | ~13–20 ms |
| Agent path (gray zone) | < 1.8 s | ~30–50 ms (memory backend) |
| Explanation | async | streams after the decision |

With managed services, add network round trips: about 2 Redis pipelines plus Qdrant (60–250 ms), so the region matters.

---

## Security
- **Transport and secrets:** TLS to every managed service; secrets only in environment variables; strict CORS allow-list; security headers and CSP (Caddy + API).
- **Authentication:** argon2 passwords; JWT access tokens (15 min) and rotating refresh tokens (reuse revokes the whole family).
- **Authorization and rate limits:** role checks on every route; rate limits (Redis for authentication, in-process for `/check` to protect the Upstash budget).
- **Data handling:** parameterised SQL only; PII masked in logs and LLM prompts; Qdrant payloads are whitelisted and contain no account numbers or personal data.
- **Third-party LLM (optional Grok):** `LLM_PROVIDER=grok` + `GROK_API_KEY` uses xAI Grok for explanations, falling back to the local Qwen and then the template. Grok never decides anything, and it only receives the output of the **egress privacy gate** ([app/llm/egress.py](backend/app/llm/egress.py)):
  1. **Allow-list:** only the decision, risk score, transaction type, amount *band*, factor labels, agent reasons, rule reasons and public policy titles are sent. Exact amounts, accounts, names, devices, locations and ids are never sent.
  2. **Regex detectors** for Indian identifiers: account/card numbers, IFSC, UPI VPA, Aadhaar, PAN, +91 mobile numbers, e-mail, IP addresses, UUIDs, device ids and masked account tails.
  3. **Microsoft Presidio** (spaCy NER plus custom IN_UPI_ID / IN_IFSC / IN_BANK_ACCOUNT recognizers) for names, places and anything else.
  4. **Verification pass:** the detectors run again on the result, and any remaining hit blocks the call.
  5. **Fail-closed:** if Presidio is missing or anything errors, nothing is sent.
  6. **Audit:** an `llm_egress` log entry records the provider, redaction counts and the sha256 of the bytes sent (never the text), plus a `sentinel_llm_egress_total{outcome}` metric. Grok's answer passes the same output guardrails as the local model.

  Data still leaves the server, so check this against your data-residency obligations (RBI) before enabling it. The default is `local`.
- **Governance:** insert-only audit log; RFC 7807 error responses.

## Testing
```bash
make test            # backend: 35 unit/API/worker tests (in-memory adapters) + frontend lint/unit
cd backend && pytest -m contract tests/contract              # same adapter suite on postgres/valkey/qdrant (testcontainers)
CONTRACT_MANAGED=1 pytest -m contract tests/contract          # ...or on your Neon/Upstash/Qdrant Cloud
make chaos           # stop postgres/valkey/qdrant/llama one at a time on a running selfhost stack
cd frontend && npx playwright test                            # smoke test /check -> /result (+ analyst ring view)
```
CI (`.github/workflows/ci.yml`) runs lint, mypy, pytest, contract tests, an ML smoke training run, the frontend build, Playwright e2e, the Docker build, compose validation and the "no paid services" check.

## Project layout
```
backend/app/   adapters/ (ports + Neon/Upstash/Qdrant/memory)  features/  scoring/  agents/  guardrails/
               llm/  graph/  services/ (pipeline, outbox, persistence, ...)  api/  workers/  scripts/
backend/migrations/   Alembic (schema, insert-only audit trigger, roles, retraining view)
ml/            data/ (synth_upi, loaders)  train_all.py  evaluate.py  thresholds.py  gnn/  scripts/  corpus/  kaggle/
frontend/      React app (10 pages), Playwright e2e
infra/         Caddy, Prometheus (+alerts), Grafana, Loki/Promtail
docs/DESIGN.md system design principles + failure matrix
```

## Troubleshooting
| Symptom | Fix |
|---|---|
| `prepared statement "__asyncpg_stmt_..." already exists` | You are on the Neon *pooled* URL with the statement cache on. Keep `DB_POOLED_PREPARED_STATEMENTS=false`. |
| First request after idle takes 1–3 s | Neon scale-to-zero cold start (expected on the free tier). Use `NEON_WARMUP_WINDOWS` during demos. |
| RAG always "evidence unavailable" | Qdrant Cloud cluster paused or wrong key. Check `/monitoring`, then run `make ingest`. |
| `degraded: models:heuristic` | No trained bundle. Run `make train` or unzip Kaggle `artifacts.zip`. |
| Explanations are always templated | llama.cpp is still downloading the GGUF (`docker compose logs llama`), or `LLM_PROVIDER=none`. |
| Upstash budget alert | See `/monitoring`. Lower traffic, or switch to the selfhost Valkey profile. |
| Browser warns about the certificate on `localhost` | Caddy's local CA. Accept it, or set a real `PUBLIC_HOSTNAME`. |
| OTP? | Mock only. Look for `mock_otp_issued` in `docker compose logs api`. |

## Data residency and compliance
For any production use with real payment data, the RBI directive on **storage of payment system data** requires that data to be stored **only in India**. Choose India regions for every data service (or self-host in India), and review the RBI fraud-risk and customer-liability directions, NPCI UPI guidelines, the DPDP Act 2023 and PMLA/FIU-IND reporting obligations with your compliance team. The policy texts in `ml/corpus/` are **paraphrased summaries** for retrieval, not official text; replace them with the official documents.

## Status: what is verified
| Area | Verified how |
|---|---|
| Backend API, pipeline, agents, guardrails, persistence, outbox semantics | 35 automated tests on the in-memory backend |
| Training, bundle loading, serving latency | real local runs (CPU) |
| End-to-end mule detection | live API test against the seeded dev server |
| Frontend | type-check, lint, unit tests, production build |
| Contract tests, chaos tests, Playwright e2e | written; run in CI (they need Docker or a browser) |
| `docker compose up` (managed and selfhost) | **not yet run by the author**. Expect small fixes on first boot, and please report them. |

## Author
**Purna Chandra Rao Parchuri** · GitHub: [@PURNACHANDRARAOPARCHURI](https://github.com/PURNACHANDRARAOPARCHURI)

Questions, bugs and ideas are welcome. Please open an issue in this repository.

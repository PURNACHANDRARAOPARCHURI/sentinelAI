# SentinelAI - ML pipeline

> **Honesty note.** synth_upi, PaySim, Sparkov, SAML-D, SynthAML, AMLSim and IBM AML are *synthetic*.
> Good metrics on them do **not** show real-world accuracy. IEEE-CIS and ULB are real but anonymised,
> and they are card data, not UPI. Treat every number here as a benchmark, not a production claim.

## Where to train
| Option | Cost | How |
|---|---|---|
| **Kaggle notebook** (recommended) | free CPU/GPU | upload `ml/kaggle/sentinelai_train.ipynb`, attach datasets, Run All, download `artifacts.zip` |
| Colab | free | same notebook; mount data from Drive |
| Local / Docker | free | `make train` (synth_upi bootstrap, ~3 min CPU) |

You never need to share account credentials. Secrets (HF token, Neon URL) go into **Kaggle Secrets**.

## Datasets (stay as files - never loaded into the databases)
| Name (`--dataset`) | Source | Role | Target / reported |
|---|---|---|---|
| `synth_upi` | `ml/data/synth_upi.py` (ours) | deployable bundle, demo, calibration, tests | - |
| `paysim` | Kaggle `ealaxi/paysim1` | primary | recall >= 85% at precision >= 80% (should be much higher) |
| `sparkov` | Kaggle `kartik2112/fraud-detection` | context / behavioural | recall >= 85% at precision >= 80% |
| `ieee` | Kaggle competition `ieee-fraud-detection` | external validation | ROC-AUC >= 0.92, PR-AUC |
| ULB | Kaggle `mlg-ulb/creditcardfraud` | benchmark (`benchmark_ulb`) | PR-AUC |
| `ibm_aml_hi_small` / `_li_small` / `_hi_medium` | Kaggle `ealtman2019/ibm-transactions-for-anti-money-laundering-aml` | network agent | PR-AUC, minority F1 (stretch 85% @ 80%) |
| `saml_d` | Kaggle `berkanoztas/synthetic-transaction-monitoring-dataset-aml` | network agent | PR-AUC, minority F1 |
| `synthaml` | SynthAML release (figshare) - set `SYNTHAML_COLS` | network agent | PR-AUC, minority F1 |
| BAF | Kaggle `sgpjesus/bank-account-fraud-dataset-neurips-2022` | drift (Evidently) | drift report |
| Elliptic | Kaggle `ellipticco/elliptic-data-set` | external graph check (`ml.gnn.train_gnn --dataset elliptic`) | GNN PR-AUC |
| AMLSim graphs | github.com/IBM/AMLSim (generate locally) | network agent | export to CSV with the IBM AML columns |

Slugs and column names follow the public releases. Every loader checks its required columns and fails with a clear message if they don't match.

## Methodology (`ml/train_all.py`)
* **Time-based split** 60/20/20: train, then validation (first half fits the calibrators, second half fits the stackers and thresholds), then test. The test set is always later in time.
* **Graph features and the known-bad list are built from train-period edges only.**
* **Imbalance** is handled with `scale_pos_weight` and class weights. There is no SMOTE on validation or test.
* **Optuna** (`--optuna-trials N`) tunes XGBoost on validation PR-AUC.
* **Isotonic calibration** is applied to each base model. The stackers are logistic regressions on out-of-fold scores, followed by isotonic recalibration.
* **Thresholds are chosen by expected cost** in Rs. (`ml/thresholds.py`): fraud loss vs OTP friction vs analyst cost, subject to an analyst-capacity cap.
* **Reports:** precision, recall, F1, minority F1, PR-AUC, ROC-AUC, recall at 1% FPR, recall at precision >= 0.80, confusion matrix, network lift (no-graph baseline vs GBDT vs full stack) and per-agent metrics.
* **Train/serve parity:** features come from `backend/app/features/features.py`, graph features from `backend/app/graph/compute.py`, agent confidences from `backend/app/agents/base.py`, and RAG features from the same embedder and the same Qdrant hybrid query (run in-memory during training).
* **Optional extra learners** (TabPFN, RealMLP) are kept only if they add at least 0.5 points of stack PR-AUC.

## Outputs
`artifacts/models/<version>/` contains `manifest.json`, `report.json`, the model files, and `reference_features.parquet` (the drift reference). `artifacts/models/CURRENT` names the version the API loads.
`--publish` uploads that version to your private Hugging Face repo and records it in Neon `model_registry` (the first model goes to production, later ones to staging).

## Using Kaggle results locally
```bash
unzip artifacts.zip -d .          # -> ./artifacts/models/...
docker compose restart api        # API loads artifacts/models/CURRENT
```
Or promote a registered version from `/monitoring` (it is downloaded from the HF Hub automatically).

## Other scripts
* `python -m ml.scripts.ingest_policies`: chunks, embeds and upserts the RAG corpus (`ml/corpus/*.md`; the files are paraphrased summaries, see the note in that folder).
* `python -m ml.scripts.build_graph_features`: the same job the 60-second graph-worker runs, run once.
* `python -m ml.scripts.seed_demo`: loads 5,000 transactions, a mule ring, a fan-in case, a circular transfer and 3 demo users.
* `python -m ml.scripts.retrain_weekly`: retrains on analyst labels plus base data, compares against production and promotes only if better.
* `python -m ml.gnn.train_gnn`: offline GINE GNN; writes the `gnn_scores_*.parquet` files used by the graph-worker.

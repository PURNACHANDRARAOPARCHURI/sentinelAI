"""Model I/O contracts shared by training (ml/) and serving. Changing these = new model version."""

from __future__ import annotations

BASE_MODELS = ("xgb", "lgb", "cat", "ecod")
AGENTS = ("behavioral", "context", "rag", "network")
NEUTRAL = 0.5

STACKER_V1_COLUMNS = list(BASE_MODELS)
STACKER_V2_COLUMNS = [
    "s1",
    *BASE_MODELS,
    *[f"{a}_signal" for a in AGENTS],  # (score - 0.5) * confidence  -> 0 when neutral
    *[f"{a}_conf" for a in AGENTS],
]
RAG_COLUMNS = [
    "max_sim_fraud",
    "max_sim_legit",
    "red_flag_hits",
    # v2 (appended): top-3 mean similarities and the share of fraud among the 5 nearest past cases
    "mean3_sim_fraud",
    "mean3_sim_legit",
    "knn5_fraud_frac",
]

MANIFEST_FILES = {
    "xgb": "xgb.json",
    "lgb": "lgb.txt",
    "cat": "cat.cbm",
    "ecod": "ecod.joblib",
    "calibrators": "calibrators.joblib",
    "stacker_v1": "stacker_v1.joblib",
    "stacker_v2": "stacker_v2.joblib",
    "behavioral": "behavioral_lgb.txt",
    "context": "context_lgb.txt",
    "network": "network_lgb.txt",
    "rag": "rag_model.joblib",
}


def stacker_v1_vector(base: dict[str, float]) -> list[float]:
    return [base[m] for m in BASE_MODELS]


def stacker_v2_vector(
    s1: float, base: dict[str, float], agents: dict[str, tuple[float, float]]
) -> list[float]:
    """agents: name -> (score, confidence). Missing / timed-out agents => (0.5, 0)."""
    sig, conf = [], []
    for a in AGENTS:
        sc, cf = agents.get(a, (NEUTRAL, 0.0))
        sig.append((sc - NEUTRAL) * cf)
        conf.append(cf)
    return [s1, *[base[m] for m in BASE_MODELS], *sig, *conf]

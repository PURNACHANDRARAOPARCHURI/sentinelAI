"""THE shared feature code (step 3). Imported by serving (pipeline) AND training (ml/),
so train/serve skew is impossible by construction.

Two pure functions define everything:
    compute_features(txn, profile, receiver_graph, velocity_1h) -> dict[str, float]
    update_profile(profile, txn) -> new profile            (rolling account behaviour)
`build_feature_frame(df)` replays a time-sorted DataFrame through the same two functions.
"""

from __future__ import annotations

import json
import math
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

TXN_TYPES = ("UPI", "NEFT", "IMPS", "RTGS", "CASH_OUT", "TRANSFER", "PAYMENT")
MAX_RECENT = 20
DAY = 86_400.0
EWMA_HALF_LIFE_S = 30 * DAY  # amount statistics decay with a 30-day half-life

FEATURE_COLUMNS: list[str] = [
    "amount",
    "log_amount",
    *[f"type_{t}" for t in TXN_TYPES],
    "hour",
    "day_of_week",
    "is_night",
    "is_weekend",
    "sender_txn_count_1h",
    "sender_txn_count_24h",
    "sender_txn_total",
    "sender_amount_mean",
    "sender_amount_std",
    "amount_zscore",
    "amount_to_mean_ratio",
    "seconds_since_last_txn",
    "new_receiver",
    "new_device",
    "new_location",
    "orig_balance_before",
    "orig_balance_error",
    "dest_balance_error",
    "amount_to_balance_ratio",
    "sender_account_age_days",
    "unique_receivers_recent",
    "recv_in_degree",
    "recv_fan_in_ratio",
    "recv_mule_score",
    "recv_hops_to_blacklist",
]

# Features the human-readable SHAP reasons refer to
FEATURE_LABELS: dict[str, str] = {
    "amount": "transaction amount",
    "log_amount": "transaction amount",
    "amount_zscore": "amount far above this account's usual",
    "amount_to_mean_ratio": "amount vs usual",
    "new_receiver": "first payment to this receiver",
    "new_device": "new device",
    "new_location": "new location",
    "is_night": "night-time transaction",
    "sender_txn_count_1h": "burst of transactions in the last hour",
    "sender_txn_count_24h": "many transactions in 24h",
    "seconds_since_last_txn": "rapid repeat transaction",
    "orig_balance_error": "sender balance inconsistency",
    "dest_balance_error": "receiver balance inconsistency",
    "amount_to_balance_ratio": "drains most of the balance",
    "sender_account_age_days": "new sender account",
    "recv_mule_score": "receiver looks like a mule account",
    "recv_fan_in_ratio": "receiver fan-in pattern",
    "recv_hops_to_blacklist": "receiver close to blacklisted accounts",
    "recv_in_degree": "receiver in-degree",
    "type_CASH_OUT": "cash-out type",
    "type_TRANSFER": "transfer type",
    "hour": "time of day",
}


@dataclass
class Txn:
    amount: float
    type: str
    ts: float  # unix seconds
    sender: str
    receiver: str
    location: str | None = None
    device_id: str | None = None
    # optional ground truth balances (PaySim style); serving derives them from the profile
    old_balance_orig: float | None = None
    new_balance_orig: float | None = None
    old_balance_dest: float | None = None
    new_balance_dest: float | None = None


def _f(d: dict[str, Any], k: str, default: float = 0.0) -> float:
    v = d.get(k)
    if v is None or v == "":
        return default
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def _list(d: dict[str, Any], k: str) -> list[str]:
    v = d.get(k)
    if not v:
        return []
    if isinstance(v, list):
        return v
    try:
        out = json.loads(v)
        return out if isinstance(out, list) else []
    except (TypeError, ValueError):
        return []


def _day_count(profile: dict[str, Any], ts: float) -> float:
    """Transactions in the current rolling 24h approximation (bucketed by UTC day pair)."""
    day = int(ts // DAY)
    pday = int(_f(profile, "day_bucket", -1))
    if pday == day:
        cur, prev = _f(profile, "day_count"), _f(profile, "prev_day_count")
    elif pday == day - 1:
        cur, prev = 0.0, _f(profile, "day_count")
    else:
        cur, prev = 0.0, 0.0
    frac = (ts % DAY) / DAY
    return cur + prev * (1 - frac)  # linear interpolation of yesterday's share


def compute_features(
    txn: Txn,
    profile: dict[str, Any],
    receiver_graph: dict[str, Any] | None = None,
    velocity_1h: int | None = None,
) -> dict[str, float]:
    rg = receiver_graph or {}
    dt = datetime.fromtimestamp(txn.ts, tz=UTC)
    # Indian Standard Time for time-of-day patterns
    ist_hour = (dt.hour + 5 + (1 if dt.minute >= 30 else 0)) % 24
    n = _f(profile, "n")
    mean = _f(profile, "amt_mean")
    var = _f(profile, "amt_var")
    std = math.sqrt(var) if var > 0 else 0.0
    last_ts = _f(profile, "last_ts", 0.0)
    recent_recv = _list(profile, "recent_receivers")
    devices = _list(profile, "devices")
    locations = _list(profile, "locations")

    # balances: use ground truth if supplied (training), else the profile's cached balance (serving)
    if txn.old_balance_orig is not None:
        bal = txn.old_balance_orig
        new_bal = txn.new_balance_orig if txn.new_balance_orig is not None else bal - txn.amount
    else:
        bal = _f(profile, "balance", 0.0)
        new_bal = bal - txn.amount if bal >= txn.amount else bal  # insufficient funds: nothing moves
    orig_err = bal - txn.amount - new_bal
    if txn.old_balance_dest is not None:
        dest_old = txn.old_balance_dest
        dest_new = txn.new_balance_dest if txn.new_balance_dest is not None else dest_old + txn.amount
    else:
        dest_old = _f(rg, "balance", 0.0)
        dest_new = dest_old + txn.amount
    dest_err = dest_old + txn.amount - dest_new

    created = _f(profile, "created_ts", txn.ts)
    if velocity_1h is not None:  # serving: Redis INCR on vel:{acct}:1h:{bucket} (includes this txn)
        vel = float(velocity_1h)
    else:  # training replay / Redis down: same bucket semantics from the profile
        same_hour = int(_f(profile, "hour_bucket", -1)) == int(txn.ts // 3600)
        vel = (_f(profile, "hour_count") if same_hour else 0.0) + 1
    feats: dict[str, float] = {
        "amount": txn.amount,
        "log_amount": math.log1p(max(txn.amount, 0.0)),
        **{f"type_{t}": 1.0 if txn.type == t else 0.0 for t in TXN_TYPES},
        "hour": float(ist_hour),
        "day_of_week": float(dt.weekday()),
        "is_night": 1.0 if ist_hour < 6 else 0.0,
        "is_weekend": 1.0 if dt.weekday() >= 5 else 0.0,
        "sender_txn_count_1h": vel,
        "sender_txn_count_24h": _day_count(profile, txn.ts) + 1,
        "sender_txn_total": n,
        "sender_amount_mean": mean,
        "sender_amount_std": std,
        "amount_zscore": (txn.amount - mean) / std
        if std > 0
        else (3.0 if n >= 3 and txn.amount > 3 * mean else 0.0),
        "amount_to_mean_ratio": txn.amount / mean if mean > 0 else 1.0,
        "seconds_since_last_txn": min(txn.ts - last_ts, 30 * DAY) if last_ts > 0 else 30 * DAY,
        "new_receiver": 0.0 if txn.receiver in recent_recv else 1.0,
        "new_device": 0.0 if (not txn.device_id or txn.device_id in devices or not devices) else 1.0,
        "new_location": 0.0 if (not txn.location or txn.location in locations or not locations) else 1.0,
        "orig_balance_before": bal,
        "orig_balance_error": orig_err,
        "dest_balance_error": dest_err,
        "amount_to_balance_ratio": txn.amount / bal if bal > 0 else 1.0,
        "sender_account_age_days": max(txn.ts - created, 0.0) / DAY,
        "unique_receivers_recent": float(len(set(recent_recv))),
        "recv_in_degree": _f(rg, "in_degree"),
        "recv_fan_in_ratio": _f(rg, "fan_in_ratio"),
        "recv_mule_score": _f(rg, "mule_score"),
        "recv_hops_to_blacklist": _f(rg, "hops_to_blacklist", 99.0),
    }
    return feats


def update_profile(profile: dict[str, Any], txn: Txn) -> dict[str, Any]:
    """Rolling behavioural profile (EWMA amount stats, recent sets, counters, balance)."""
    p = dict(profile)
    n = _f(p, "n")
    last_ts = _f(p, "last_ts", txn.ts)
    decay = 0.5 ** (max(txn.ts - last_ts, 0.0) / EWMA_HALF_LIFE_S) if n > 0 else 0.0
    w = 1.0 / (min(n, 50) + 1)  # behaves like a mean for small n, EWMA afterwards
    w = max(w, 1 - decay) if n > 0 else 1.0
    mean = _f(p, "amt_mean")
    diff = txn.amount - mean
    new_mean = mean + w * diff
    new_var = (1 - w) * (_f(p, "amt_var") + w * diff * diff)

    day = int(txn.ts // DAY)
    pday = int(_f(p, "day_bucket", -1))
    if pday == day:
        p["day_count"] = _f(p, "day_count") + 1
    else:
        p["prev_day_count"] = _f(p, "day_count") if pday == day - 1 else 0.0
        p["day_count"] = 1.0
        p["day_bucket"] = day
    hour = int(txn.ts // 3600)
    p["hour_count"] = _f(p, "hour_count") + 1 if int(_f(p, "hour_bucket", -1)) == hour else 1.0
    p["hour_bucket"] = hour

    def _push(key: str, val: str | None, cap: int) -> None:
        if not val:
            return
        items = [x for x in _list(p, key) if x != val] + [val]
        p[key] = json.dumps(items[-cap:])

    _push("recent_receivers", txn.receiver, MAX_RECENT)
    _push("devices", txn.device_id, 5)
    _push("locations", txn.location, 5)
    p.update({"n": n + 1, "amt_mean": new_mean, "amt_var": max(new_var, 0.0), "last_ts": txn.ts})
    p.setdefault("created_ts", txn.ts)
    if txn.new_balance_orig is not None:
        p["balance"] = txn.new_balance_orig
    elif "balance" in p:
        p["balance"] = max(_f(p, "balance") - txn.amount, 0.0)
    return p


def to_vector(feats: dict[str, float], columns: Iterable[str] = FEATURE_COLUMNS) -> list[float]:
    return [float(feats.get(c, 0.0)) for c in columns]


# ---------------------------------------------------------------- agent feature views (shared too)
CITY_COORDS: dict[str, tuple[float, float]] = {
    "mumbai": (19.08, 72.88),
    "delhi": (28.61, 77.21),
    "bengaluru": (12.97, 77.59),
    "bangalore": (12.97, 77.59),
    "hyderabad": (17.39, 78.49),
    "chennai": (13.08, 80.27),
    "kolkata": (22.57, 88.36),
    "pune": (18.52, 73.86),
    "ahmedabad": (23.02, 72.57),
    "jaipur": (26.91, 75.79),
    "lucknow": (26.85, 80.95),
    "kochi": (9.93, 76.27),
    "chandigarh": (30.73, 76.78),
    "indore": (22.72, 75.86),
    "bhopal": (23.26, 77.41),
    "patna": (25.59, 85.14),
    "guwahati": (26.14, 91.74),
    "noida": (28.54, 77.39),
    "gurugram": (28.46, 77.03),
    "jamtara": (23.96, 86.80),
    "visakhapatnam": (17.69, 83.22),
    "nagpur": (21.15, 79.09),
    "surat": (21.17, 72.83),
    "goa": (15.30, 74.12),
    "dubai": (25.20, 55.27),
    "singapore": (1.35, 103.82),
    "london": (51.51, -0.13),
}


def city_distance_km(a: str | None, b: str | None) -> float:
    if not a or not b:
        return 0.0
    ca, cb = CITY_COORDS.get(a.strip().lower()), CITY_COORDS.get(b.strip().lower())
    if not ca or not cb:
        return 0.0 if a.strip().lower() == b.strip().lower() else 500.0  # unknown city: moderate distance
    lat1, lon1, lat2, lon2 = map(math.radians, (*ca, *cb))
    h = math.sin((lat2 - lat1) / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin((lon2 - lon1) / 2) ** 2
    return 2 * 6371 * math.asin(math.sqrt(h))


BEHAVIORAL_COLUMNS = [
    "amount_zscore",
    "amount_to_mean_ratio",
    "sender_txn_count_1h",
    "sender_txn_count_24h",
    "log_seconds_since_last",
    "new_receiver",
    "new_device",
    "new_location",
    "is_night",
    "sender_txn_total",
    "unique_receivers_recent",
    "amount_to_balance_ratio",
    # v2 (appended)
    "log_amount",
    "sender_account_age_days",
]
CONTEXT_COLUMNS = [
    "log_amount",
    "hour",
    "is_night",
    "is_weekend",
    *[f"type_{t}" for t in TXN_TYPES],
    "distance_km",
    "new_location",
    "amount_to_balance_ratio",
    "sender_account_age_days",
]
GRAPH_FIELDS = [
    "in_degree",
    "out_degree",
    "fan_in_ratio",
    "unique_counterparties_24h",
    "hops_to_blacklist",
    "cycle_count_3",
    "pagerank",
    "pass_through_ratio",
    "account_age_days",
    "gnn_score",
]
NETWORK_COLUMNS = (
    [f"s_{f}" for f in GRAPH_FIELDS] + [f"r_{f}" for f in GRAPH_FIELDS] + ["log_amount", "new_receiver"]
)


def behavioral_vector(feats: dict[str, float]) -> list[float]:
    f = dict(feats)
    f["log_seconds_since_last"] = math.log1p(max(f.get("seconds_since_last_txn", 0.0), 0.0))
    return to_vector(f, BEHAVIORAL_COLUMNS)


def context_vector(feats: dict[str, float], location: str | None, last_location: str | None) -> list[float]:
    f = dict(feats)
    f["distance_km"] = city_distance_km(location, last_location)
    return to_vector(f, CONTEXT_COLUMNS)


def network_vector(
    sender_g: dict[str, Any], receiver_g: dict[str, Any], feats: dict[str, float]
) -> list[float]:
    out = [_f(sender_g, k, 99.0 if k == "hops_to_blacklist" else 0.0) for k in GRAPH_FIELDS]
    out += [_f(receiver_g, k, 99.0 if k == "hops_to_blacklist" else 0.0) for k in GRAPH_FIELDS]
    return out + [feats.get("log_amount", 0.0), feats.get("new_receiver", 0.0)]


def last_location(profile: dict[str, Any]) -> str | None:
    locs = _list(profile, "locations")
    return locs[-1] if locs else None


def amount_band(amount: float) -> str:
    for lim, band in (
        (1_000, "<1k"),
        (10_000, "1k-10k"),
        (50_000, "10k-50k"),
        (200_000, "50k-2L"),
        (1_000_000, "2L-10L"),
    ):
        if amount < lim:
            return band
    return ">10L"


def build_feature_frame(df: Any, receiver_graph: dict[str, dict[str, Any]] | None = None) -> Any:
    """Training-side replay through the SAME functions. df must have columns:
    ts (unix s), amount, type, sender, receiver, [location, device_id,
    old_balance_orig, new_balance_orig, old_balance_dest, new_balance_dest]."""
    import pandas as pd

    df = df.sort_values("ts", kind="stable")
    profiles: dict[str, dict[str, Any]] = {}
    rows: list[list[float]] = []
    cols = df.columns

    def get(r: Any, k: str) -> Any:
        return getattr(r, k) if k in cols else None

    for r in df.itertuples(index=False):
        t = Txn(
            amount=float(r.amount),
            type=str(r.type),
            ts=float(r.ts),
            sender=str(r.sender),
            receiver=str(r.receiver),
            location=get(r, "location"),
            device_id=get(r, "device_id"),
            old_balance_orig=get(r, "old_balance_orig"),
            new_balance_orig=get(r, "new_balance_orig"),
            old_balance_dest=get(r, "old_balance_dest"),
            new_balance_dest=get(r, "new_balance_dest"),
        )
        prof = profiles.get(t.sender, {})
        rg = (receiver_graph or {}).get(t.receiver)
        rows.append(to_vector(compute_features(t, prof, rg)))
        profiles[t.sender] = update_profile(prof, t)
    return pd.DataFrame(rows, columns=FEATURE_COLUMNS, index=df.index)

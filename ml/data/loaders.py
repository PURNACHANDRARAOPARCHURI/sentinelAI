"""Dataset loaders -> canonical schema used by app.features.features.build_feature_frame:

    ts (unix s), amount, type (one of TXN_TYPES), sender, receiver, location, device_id,
    old_balance_orig, new_balance_orig, old_balance_dest, new_balance_dest (NaN if unknown), is_fraud

Datasets stay as files (CSV/Parquet) - never loaded into the databases.
Kaggle slugs are listed in ml/README.md. Column names follow the public releases; if a release
changes its columns, adjust the mapping here (every loader validates required columns first).
Type mappings are lossy by necessity (e.g. PaySim CASH_IN -> NEFT); they are documented per loader.
"""

from __future__ import annotations

import glob
import os
from collections.abc import Callable
from pathlib import Path

import numpy as np
import pandas as pd

T0 = 1_700_000_000  # arbitrary epoch anchor for datasets with relative time
CANON = [
    "ts",
    "amount",
    "type",
    "sender",
    "receiver",
    "location",
    "device_id",
    "old_balance_orig",
    "new_balance_orig",
    "old_balance_dest",
    "new_balance_dest",
    "is_fraud",
]


def _find(root: str, *patterns: str) -> str:
    for p in patterns:
        hits = glob.glob(os.path.join(root, "**", p), recursive=True)
        if hits:
            return sorted(hits)[0]
    raise FileNotFoundError(f"none of {patterns} under {root}")


def _need(df: pd.DataFrame, cols: list[str], name: str) -> None:
    missing = [c for c in cols if c not in df.columns]
    if missing:
        raise ValueError(f"{name}: missing columns {missing}; got {list(df.columns)[:20]}")


def _finish(df: pd.DataFrame) -> pd.DataFrame:
    for c in CANON:
        if c not in df.columns:
            df[c] = np.nan if c.startswith(("old_", "new_")) else None
    extras = [c for c in df.columns if c.startswith("x_")]  # benchmark-only signals (not used by the API)
    df = df[CANON + extras].copy()
    df["is_fraud"] = df["is_fraud"].astype(int)
    df["amount"] = df["amount"].astype(float).clip(lower=0.01)
    return df.sort_values("ts", kind="stable").reset_index(drop=True)


def _sample(df: pd.DataFrame, max_rows: int | None, label: str = "is_fraud") -> pd.DataFrame:
    """Keep ALL positives + a time-contiguous slice of negatives is wrong (breaks profiles), so we
    sample whole SENDERS instead: behaviour profiles stay complete."""
    if not max_rows or len(df) <= max_rows:
        return df
    frac = max_rows / len(df)
    senders = df["sender"].drop_duplicates()
    keep = set(senders.sample(frac=frac, random_state=7))
    keep |= set(df.loc[df[label] == 1, "sender"])
    return df[df["sender"].isin(keep)]


# ----------------------------------------------------------------------------- PaySim (ealaxi/paysim1)
def load_paysim(root: str, max_rows: int | None = None) -> pd.DataFrame:
    df = pd.read_csv(_find(root, "PS_*.csv", "paysim*.csv"))
    _need(
        df,
        [
            "step",
            "type",
            "amount",
            "nameOrig",
            "nameDest",
            "oldbalanceOrg",
            "newbalanceOrig",
            "oldbalanceDest",
            "newbalanceDest",
            "isFraud",
        ],
        "paysim",
    )
    tmap = {
        "CASH_IN": "NEFT",
        "CASH_OUT": "CASH_OUT",
        "DEBIT": "IMPS",
        "PAYMENT": "PAYMENT",
        "TRANSFER": "TRANSFER",
    }
    out = pd.DataFrame(
        {
            "ts": T0 + df["step"] * 3600 + (df.index % 3600),  # step = hour; spread within the hour
            "amount": df["amount"],
            "type": df["type"].map(tmap),
            "sender": df["nameOrig"],
            "receiver": df["nameDest"],
            "old_balance_orig": df["oldbalanceOrg"],
            "new_balance_orig": df["newbalanceOrig"],
            "old_balance_dest": df["oldbalanceDest"],
            "new_balance_dest": df["newbalanceDest"],
            "is_fraud": df["isFraud"],
        }
    )
    return _finish(_sample(out, max_rows))


# ----------------------------------------------------------------------------- Sparkov (kartik2112/fraud-detection)
def load_sparkov(root: str, max_rows: int | None = None) -> pd.DataFrame:
    files = [_find(root, "fraudTrain.csv")]
    try:
        files.append(_find(root, "fraudTest.csv"))
    except FileNotFoundError:
        pass
    df = pd.concat([pd.read_csv(f) for f in files], ignore_index=True)
    _need(
        df,
        ["unix_time", "cc_num", "merchant", "category", "amt", "city", "is_fraud"],
        "sparkov",
    )
    out = pd.DataFrame(
        {
            "ts": df["unix_time"].astype(float),
            "amount": df["amt"],
            "type": np.where(df["category"].str.contains("_net"), "UPI", "PAYMENT"),  # online vs POS
            "sender": df["cc_num"].astype(str),
            "receiver": df["merchant"].astype(str),
            "location": df["city"],
            "is_fraud": df["is_fraud"],
        }
    )
    # benchmark-only signals the canonical schema has no slot for
    out["x_category"] = df["category"].astype("category").cat.codes.astype(float)
    if "dob" in df:
        age = (
            pd.to_datetime(df["unix_time"], unit="s") - pd.to_datetime(df["dob"], errors="coerce")
        ).dt.days / 365.25
        out["x_age"] = age.astype(float)
    if {"lat", "long", "merch_lat", "merch_long"} <= set(df.columns):
        lat1, lon1, lat2, lon2 = (
            np.radians(df[c].astype(float)) for c in ("lat", "long", "merch_lat", "merch_long")
        )
        a = np.sin((lat2 - lat1) / 2) ** 2 + np.cos(lat1) * np.cos(lat2) * np.sin((lon2 - lon1) / 2) ** 2
        out["x_merchant_km"] = 6371 * 2 * np.arcsin(np.sqrt(a))
    if "city_pop" in df:
        out["x_log_city_pop"] = np.log1p(df["city_pop"].astype(float))
    if "gender" in df:
        out["x_gender_f"] = (df["gender"] == "F").astype(float)
    return _finish(_sample(out, max_rows))


# ----------------------------------------------------------------------------- IEEE-CIS (competition ieee-fraud-detection)
def load_ieee(root: str, max_rows: int | None = None) -> pd.DataFrame:
    tx = pd.read_csv(_find(root, "train_transaction.csv"))
    _need(
        tx,
        [
            "TransactionID",
            "TransactionDT",
            "TransactionAmt",
            "ProductCD",
            "card1",
            "isFraud",
        ],
        "ieee",
    )
    try:
        ident = pd.read_csv(_find(root, "train_identity.csv"), usecols=["TransactionID", "DeviceInfo"])
        tx = tx.merge(ident, on="TransactionID", how="left")
    except (FileNotFoundError, ValueError):
        tx["DeviceInfo"] = None
    # common "uid" construction for IEEE-CIS: card1 + addr1 + first-seen day
    uid = (
        tx["card1"].astype(str)
        + "_"
        + tx.get("card2", pd.Series("", index=tx.index)).astype(str)
        + "_"
        + tx.get("addr1", pd.Series("", index=tx.index)).astype(str)
    )
    out = pd.DataFrame(
        {
            "ts": T0 + tx["TransactionDT"].astype(float),
            "amount": tx["TransactionAmt"],
            "type": tx["ProductCD"]
            .map(
                {
                    "W": "PAYMENT",
                    "C": "UPI",
                    "R": "TRANSFER",
                    "H": "PAYMENT",
                    "S": "IMPS",
                }
            )
            .fillna("PAYMENT"),
            "sender": uid,
            "receiver": tx["ProductCD"].astype(str)
            + "_"
            + tx.get("R_emaildomain", pd.Series("na", index=tx.index)).astype(str),
            "location": tx.get("addr2", pd.Series(None, index=tx.index)).astype(str),
            "device_id": tx["DeviceInfo"],
            "is_fraud": tx["isFraud"],
        }
    )
    return _finish(_sample(out, max_rows))


# ----------------------------------------------------------------------------- IBM AML (ealtman2019/ibm-transactions-for-anti-money-laundering-aml)
def load_ibm_aml(root: str, max_rows: int | None = None, variant: str = "HI-Small") -> pd.DataFrame:
    df = pd.read_csv(_find(root, f"{variant}_Trans.csv"))
    _need(
        df,
        [
            "Timestamp",
            "From Bank",
            "Account",
            "To Bank",
            "Account.1",
            "Amount Paid",
            "Payment Format",
            "Is Laundering",
        ],
        "ibm_aml",
    )
    fmt = {
        "ACH": "NEFT",
        "Wire": "RTGS",
        "Cheque": "TRANSFER",
        "Credit Card": "PAYMENT",
        "Cash": "CASH_OUT",
        "Reinvestment": "TRANSFER",
        "Bitcoin": "TRANSFER",
    }
    out = pd.DataFrame(
        {
            "ts": pd.to_datetime(df["Timestamp"]).astype("int64") / 1e9,
            "amount": df["Amount Paid"],
            "type": df["Payment Format"].map(fmt).fillna("TRANSFER"),
            "sender": df["From Bank"].astype(str) + "-" + df["Account"].astype(str),
            "receiver": df["To Bank"].astype(str) + "-" + df["Account.1"].astype(str),
            "is_fraud": df["Is Laundering"],
        }
    )
    out["x_format"] = df["Payment Format"].astype("category").cat.codes.astype(float)
    out["x_cross_bank"] = (df["From Bank"] != df["To Bank"]).astype(float)
    out["x_self_transfer"] = (out["sender"] == out["receiver"]).astype(float)
    if {"Payment Currency", "Receiving Currency"} <= set(df.columns):
        out["x_currency_mismatch"] = (df["Payment Currency"] != df["Receiving Currency"]).astype(float)
        out["x_pay_currency"] = df["Payment Currency"].astype("category").cat.codes.astype(float)
    if "Amount Received" in df:
        out["x_recv_to_paid"] = (df["Amount Received"] / df["Amount Paid"].replace(0, np.nan)).astype(float)
    out["x_round_amount"] = (df["Amount Paid"] % 100 == 0).astype(float)
    return _finish(_sample(out, max_rows))


# ----------------------------------------------------------------------------- SAML-D (berkanoztas/synthetic-transaction-monitoring-dataset-aml)
def load_saml_d(root: str, max_rows: int | None = None) -> pd.DataFrame:
    df = pd.read_csv(_find(root, "SAML-D.csv", "*.csv"))
    _need(
        df,
        [
            "Time",
            "Date",
            "Sender_account",
            "Receiver_account",
            "Amount",
            "Payment_type",
            "Is_laundering",
        ],
        "saml_d",
    )
    pmap = {
        "Cash Deposit": "NEFT",
        "Cash Withdrawal": "CASH_OUT",
        "Cheque": "TRANSFER",
        "ACH": "NEFT",
        "Credit card": "PAYMENT",
        "Debit card": "PAYMENT",
        "Cross-border": "RTGS",
    }
    out = pd.DataFrame(
        {
            "ts": pd.to_datetime(df["Date"].astype(str) + " " + df["Time"].astype(str)).astype("int64") / 1e9,
            "amount": df["Amount"],
            "type": df["Payment_type"].map(pmap).fillna("TRANSFER"),
            "sender": df["Sender_account"].astype(str),
            "receiver": df["Receiver_account"].astype(str),
            "location": df.get("Sender_bank_location"),
            "is_fraud": df["Is_laundering"],
        }
    )
    out["x_ptype"] = df["Payment_type"].astype("category").cat.codes.astype(float)
    if {"Payment_currency", "Received_currency"} <= set(df.columns):
        out["x_currency_mismatch"] = (df["Payment_currency"] != df["Received_currency"]).astype(float)
        out["x_pay_currency"] = df["Payment_currency"].astype("category").cat.codes.astype(float)
        out["x_recv_currency"] = df["Received_currency"].astype("category").cat.codes.astype(float)
    if {"Sender_bank_location", "Receiver_bank_location"} <= set(df.columns):
        out["x_cross_border"] = (df["Sender_bank_location"] != df["Receiver_bank_location"]).astype(float)
        out["x_recv_location"] = df["Receiver_bank_location"].astype("category").cat.codes.astype(float)
    out["x_round_amount"] = (df["Amount"] % 100 == 0).astype(float)
    return _finish(_sample(out, max_rows))


# ----------------------------------------------------------------------------- SynthAML (figshare release; columns vary by version)
def load_synthaml(root: str, max_rows: int | None = None) -> pd.DataFrame:
    """SynthAML ships transactions + alert labels. Map via env SYNTHAML_COLS if your copy differs:
    SYNTHAML_COLS='ts=Timestamp,amount=Amount,sender=AccountID,receiver=CounterpartyID,is_fraud=Label'."""
    df = pd.read_csv(_find(root, "*ransaction*.csv", "*.csv"))
    spec = os.environ.get(
        "SYNTHAML_COLS",
        "ts=Timestamp,amount=Amount,sender=AccountID,receiver=CounterpartyID,is_fraud=Label",
    )
    cols = dict(kv.split("=") for kv in spec.split(","))
    _need(df, list(cols.values()), "synthaml (set SYNTHAML_COLS)")
    out = pd.DataFrame({k: df[v] for k, v in cols.items()})
    out["ts"] = pd.to_datetime(out["ts"]).astype("int64") / 1e9 if out["ts"].dtype == object else out["ts"]
    out["type"] = "TRANSFER"
    return _finish(_sample(out, max_rows))


# ----------------------------------------------------------------------------- synth_upi (ours)
def load_synth_upi(root: str, max_rows: int | None = None) -> pd.DataFrame:
    p = Path(root) / "synth_upi.parquet"
    if p.exists():
        df = pd.read_parquet(p)
    else:
        from ml.data.synth_upi import generate

        df, _ = generate()
    return _finish(_sample(df, max_rows))


LOADERS: dict[str, Callable[..., pd.DataFrame]] = {
    "synth_upi": load_synth_upi,
    "paysim": load_paysim,
    "sparkov": load_sparkov,
    "ieee": load_ieee,
    "ibm_aml_hi_small": lambda r, m=None: load_ibm_aml(r, m, "HI-Small"),
    "ibm_aml_li_small": lambda r, m=None: load_ibm_aml(r, m, "LI-Small"),
    "ibm_aml_hi_medium": lambda r, m=None: load_ibm_aml(r, m, "HI-Medium"),
    "saml_d": load_saml_d,
    "synthaml": load_synthaml,
}


# ----------------------------------------------------------------------------- benchmark-only datasets
def benchmark_ulb(root: str) -> dict:
    """ULB credit card (mlg-ulb/creditcardfraud): PCA features only, no accounts -> standalone XGB benchmark."""
    import xgboost as xgb

    from ml.evaluate import report, time_split

    df = pd.read_csv(_find(root, "creditcard.csv"))
    tr, va, te = time_split(df, "Time")
    feats = [c for c in df.columns if c not in ("Time", "Class")]
    spw = (tr["Class"] == 0).sum() / max((tr["Class"] == 1).sum(), 1)
    m = xgb.XGBClassifier(
        n_estimators=400,
        max_depth=5,
        learning_rate=0.05,
        scale_pos_weight=spw,
        eval_metric="aucpr",
        tree_method="hist",
    )
    m.fit(tr[feats], tr["Class"], eval_set=[(va[feats], va["Class"])], verbose=False)
    return report(te["Class"].values, m.predict_proba(te[feats])[:, 1], name="ulb_test")


def load_baf_months(root: str) -> pd.DataFrame:
    """Bank Account Fraud (sgpjesus/bank-account-fraud-dataset-neurips-2022) - used for drift (Evidently) only."""
    return pd.read_csv(_find(root, "Base.csv", "*.csv"))

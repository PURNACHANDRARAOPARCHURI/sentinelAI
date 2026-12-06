import pandas as pd
import pytest

from app.features.features import (
    FEATURE_COLUMNS,
    Txn,
    build_feature_frame,
    city_distance_km,
    compute_features,
    to_vector,
    update_profile,
)

T0 = 1_760_000_000.0


def _txns():
    return [
        Txn(amount=a, type="UPI", ts=T0 + i * 600, sender="A", receiver=r, device_id="d1", location="Mumbai")
        for i, (a, r) in enumerate([(500, "B"), (700, "B"), (650, "C"), (600, "B"), (40_000, "Z")])
    ]


def test_train_serve_parity():
    """build_feature_frame (training) == sequential compute_features/update_profile (serving)."""
    txns = _txns()
    prof: dict = {}
    online = []
    for t in txns:
        online.append(to_vector(compute_features(t, prof)))
        prof = update_profile(prof, t)
    df = pd.DataFrame(
        [
            {
                "ts": t.ts,
                "amount": t.amount,
                "type": t.type,
                "sender": t.sender,
                "receiver": t.receiver,
                "device_id": t.device_id,
                "location": t.location,
            }
            for t in txns
        ]
    )
    offline = build_feature_frame(df)
    assert list(offline.columns) == FEATURE_COLUMNS
    import numpy as np

    assert np.allclose(offline.values, np.asarray(online))


def test_behavioural_signals():
    prof: dict = {}
    for t in _txns()[:4]:
        prof = update_profile(prof, t)
    f = compute_features(_txns()[4], prof)
    assert f["new_receiver"] == 1.0
    assert f["amount_zscore"] > 3
    assert f["sender_txn_count_24h"] >= 5
    f2 = compute_features(Txn(500, "UPI", T0 + 3000, "A", "B"), prof)
    assert f2["new_receiver"] == 0.0


def test_balance_errors_paysim_style():
    t = Txn(
        amount=1000,
        type="TRANSFER",
        ts=T0,
        sender="A",
        receiver="B",
        old_balance_orig=1000,
        new_balance_orig=1000,
        old_balance_dest=0,
        new_balance_dest=0,
    )
    f = compute_features(t, {})
    assert f["orig_balance_error"] == -1000  # balance did not move although money left
    assert f["dest_balance_error"] == 1000


def test_distance():
    assert city_distance_km("Mumbai", "Delhi") == pytest.approx(1150, rel=0.05)
    assert city_distance_km("Mumbai", "mumbai") == 0

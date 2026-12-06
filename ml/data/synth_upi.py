"""synth_upi - INR UPI / IMPS / NEFT / RTGS transaction simulator.

FOR DEMO, CALIBRATION AND TESTS ONLY. Metrics measured on this data say nothing about
real-world performance.

Scenarios (label `scenario`):
  normal            everyday P2P / merchant payments with per-customer habits
  collect_request   victim approves a UPI collect request from a new "refund"/"KYC" payee
  qr_scam           victim scans a QR "to receive money" -> burst of payments to a new payee
  remote_access     screen-sharing app: new device, night, IMPS/UPI drain to new receivers
  mule_ring         victims -> fan-in mule accounts -> pass-through to aggregator -> CASH_OUT
  circular          A -> B -> C -> A round-tripping (layering)
  account_takeover  SIM swap / credential theft: new device + other city, daytime drain to new payees
  structuring       smurfing: a freshly funded account splits money into many just-below-Rs.50,000 payments
  investment_scam   "task"/trading scam: escalating payments to the same new payee over several days
Hard LEGITIMATE cases (label 0, scenario `legit_*`) that look suspicious on purpose:
  legit_rent        large monthly transfer to a known payee (landlord / EMI)
  legit_travel      customer travels: other city, own device, ordinary merchant spending
  legit_new_phone   phone upgrade: every later payment comes from a new device
  legit_festival    Diwali-style shopping burst at merchants, 2-4x the usual amount
  legit_big_purchase one large merchant purchase (electronics / jewellery) from own device and city
Balances are simulated so PaySim-style balance features are meaningful.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np
import pandas as pd

CITIES = [
    "Mumbai",
    "Delhi",
    "Bengaluru",
    "Hyderabad",
    "Chennai",
    "Kolkata",
    "Pune",
    "Ahmedabad",
    "Jaipur",
    "Lucknow",
    "Kochi",
    "Chandigarh",
    "Indore",
    "Patna",
    "Guwahati",
]
FRAUD_CITIES = ["Jamtara", "Dubai", "Noida", "Gurugram"]
TYPE_P = {
    "UPI": 0.62,
    "IMPS": 0.11,
    "NEFT": 0.09,
    "RTGS": 0.01,
    "PAYMENT": 0.11,
    "TRANSFER": 0.04,
    "CASH_OUT": 0.02,
}
DAY = 86_400
GENERATOR_VERSION = 2  # 2: + account_takeover / structuring / investment_scam and legit_* hard negatives
FRAUD_SCENARIOS = (
    "collect_request",
    "qr_scam",
    "remote_access",
    "mule_ring",
    "circular",
    "account_takeover",
    "structuring",
    "investment_scam",
)
FRAUD_P = (0.18, 0.14, 0.14, 0.24, 0.05, 0.10, 0.07, 0.08)
LEGIT_HARD = (
    "legit_rent",
    "legit_travel",
    "legit_new_phone",
    "legit_festival",
    "legit_big_purchase",
)


@dataclass
class World:
    rng: np.random.Generator
    t0: float
    balances: dict[str, float] = field(default_factory=dict)
    created: dict[str, float] = field(default_factory=dict)
    rows: list[dict] = field(default_factory=list)
    id_offset: int = (
        0  # separate account-number namespace per world (multi-world training)
    )

    def acct(self, prefix: str, i: int) -> str:
        return f"{prefix}{i + self.id_offset:010d}"

    def pay(
        self,
        ts: float,
        s: str,
        r: str,
        amount: float,
        typ: str,
        loc: str,
        dev: str,
        fraud: int,
        scenario: str,
    ) -> None:
        amount = round(max(amount, 1.0), 2)
        ob, od = self.balances.get(s, 0.0), self.balances.get(r, 0.0)
        ok = ob >= amount
        nb = ob - amount if ok else ob
        nd = od + amount if ok else od
        self.balances[s], self.balances[r] = nb, nd
        self.rows.append(
            {
                "ts": ts,
                "amount": amount,
                "type": typ,
                "sender": s,
                "receiver": r,
                "location": loc,
                "device_id": dev,
                "old_balance_orig": ob,
                "new_balance_orig": nb,
                "old_balance_dest": od,
                "new_balance_dest": nd,
                "is_fraud": fraud,
                "scenario": scenario,
                "executed": int(ok),
            }
        )


def generate(
    n_customers: int = 2000,
    days: int = 30,
    fraud_rate: float = 0.012,
    seed: int = 7,
    n_mule_rings: int = 6,
    hard_legit_rate: float = 0.12,
    id_offset: int = 0,
    t_end: float | None = None,
) -> tuple[pd.DataFrame, dict]:
    rng = np.random.default_rng(seed)
    t0 = 1_754_000_000.0 if t_end is None else t_end - days * DAY  # Aug 2025
    w = World(rng=rng, t0=t0, id_offset=id_offset)
    custs = [w.acct("SB", i) for i in range(n_customers)]
    merchants = [w.acct("MR", i) for i in range(max(n_customers // 20, 20))]
    profile = {}
    for c in custs:
        w.created[c] = w.t0 - float(rng.uniform(30, 2000)) * DAY
        profile[c] = {
            "city": rng.choice(CITIES),
            "device": f"dev-{c[-6:]}",
            "rate": rng.gamma(2.0, 0.8),
            "amt_mu": rng.normal(7.0, 0.8),
            "friends": list(rng.choice(custs, size=6, replace=False)),
            "night_owl": rng.random() < 0.1,
        }
        p = profile[c]
        expected_spend = p["rate"] * days * float(np.exp(p["amt_mu"] + 0.245)) * 1.6
        # savings cover several periods of normal spending, so ordinary payments never "drain" the account
        w.balances[c] = float(rng.lognormal(10.8, 1.0)) + expected_spend * float(
            rng.uniform(2, 6)
        )
    for m in merchants:
        w.balances[m] = 5e5
        w.created[m] = w.t0 - 1500 * DAY

    # ---- mule infrastructure
    mules, aggregators, blacklist = [], [], set()
    for k in range(n_mule_rings):
        ring = [w.acct("MU", k * 10 + j) for j in range(int(rng.integers(3, 6)))]
        agg = w.acct("AG", k)
        for m in ring + [agg]:
            w.balances[m] = float(rng.uniform(50, 2000))
            if (
                rng.random() < 0.3
            ):  # dormant / rented accounts that suddenly turn active (FIU red flag)
                w.created[m] = w.t0 - float(rng.uniform(100, 1500)) * DAY
            else:  # freshly opened accounts
                w.created[m] = w.t0 + float(rng.uniform(0, days * 0.3)) * DAY
        mules += ring
        aggregators.append(agg)
        if k % 2 == 0:
            blacklist.add(
                agg
            )  # half of the aggregators are already known to FIU / NPCI lists
    fraudsters = [w.acct("FR", i) for i in range(40)]
    for f_ in fraudsters:
        w.balances[f_] = 1000.0
        w.created[f_] = w.t0 + float(rng.uniform(0, days)) * DAY

    # ---- normal traffic
    for c in custs:
        p = profile[c]
        n = rng.poisson(p["rate"] * days)
        for _ in range(n):
            day = rng.uniform(0, days)
            hour = rng.normal(22 if p["night_owl"] else 14, 3.5) % 24
            ts = w.t0 + int(day) * DAY + hour * 3600 - 5.5 * 3600  # IST -> UTC
            typ = rng.choice(list(TYPE_P), p=list(TYPE_P.values()))
            r = (
                rng.choice(merchants)
                if typ == "PAYMENT" or rng.random() < 0.45
                else rng.choice(p["friends"])
            )
            amt = float(rng.lognormal(p["amt_mu"], 0.7))
            if typ == "RTGS":
                amt = max(amt * 40, 2_00_000)
            if typ in ("NEFT", "IMPS"):
                amt *= 3
            loc = p["city"] if rng.random() < 0.93 else rng.choice(CITIES)
            dev = p["device"] if rng.random() < 0.97 else f"dev-new-{rng.integers(1e9)}"
            w.pay(ts, c, r, amt, typ, loc, dev, 0, "normal")
        if rng.random() < 0.3:  # salary credits
            w.pay(
                w.t0 + rng.uniform(0, 3) * DAY,
                merchants[0],
                c,
                float(rng.lognormal(10.5, 0.5)),
                "NEFT",
                "Mumbai",
                "corp-payroll",
                0,
                "normal",
            )

    # ---- hard legitimate cases: look risky on one signal, but are genuine (teach the models not to over-flag)
    def ist(day: float, hour: float) -> float:
        return w.t0 + int(day) * DAY + hour * 3600 - 5.5 * 3600

    for c in custs:
        if rng.random() >= hard_legit_rate:
            continue
        p = profile[c]
        kind = rng.choice(LEGIT_HARD)
        usual = float(np.exp(p["amt_mu"]))
        if kind == "legit_rent":
            landlord = p["friends"][0]
            for d in (1.0, min(days - 1.0, 31.0)) if days > 20 else (1.0,):
                amt = float(np.clip(usual * rng.uniform(8, 20), 8_000, 60_000))
                w.pay(ist(d + rng.uniform(0, 3), rng.uniform(9, 20)), c, landlord, amt,
                      rng.choice(["UPI", "NEFT", "IMPS"]), p["city"], p["device"], 0, kind)  # fmt: skip
        elif kind == "legit_travel":
            city = rng.choice([x for x in CITIES if x != p["city"]])
            d0 = rng.uniform(days * 0.1, days * 0.9)
            for _ in range(int(rng.integers(3, 9))):
                w.pay(ist(d0 + rng.uniform(0, 4), rng.uniform(8, 22)), c, rng.choice(merchants),
                      float(rng.lognormal(p["amt_mu"], 0.6)), rng.choice(["UPI", "PAYMENT"]), city, p["device"], 0, kind)  # fmt: skip
        elif kind == "legit_new_phone":
            dev = f"dev-upgrade-{rng.integers(1e9)}"
            d0 = rng.uniform(days * 0.1, days * 0.8)
            for _ in range(int(rng.integers(3, 8))):
                r = (
                    rng.choice(merchants)
                    if rng.random() < 0.6
                    else rng.choice(p["friends"])
                )
                w.pay(ist(d0 + rng.uniform(0, days - d0), rng.uniform(9, 21)), c, r,
                      float(rng.lognormal(p["amt_mu"], 0.7)), "UPI", p["city"], dev, 0, kind)  # fmt: skip
        elif kind == "legit_festival":
            d0 = rng.uniform(days * 0.1, days * 0.9)
            for i in range(int(rng.integers(5, 11))):
                w.pay(ist(d0, 17 + i * rng.uniform(0.1, 0.5)), c, rng.choice(merchants),
                      usual * rng.uniform(2, 4), rng.choice(["UPI", "PAYMENT"]), p["city"], p["device"], 0, kind)  # fmt: skip
        else:  # legit_big_purchase
            bal = w.balances[c]
            amt = float(np.clip(bal * rng.uniform(0.2, 0.6), 20_000, 3_00_000))
            w.pay(ist(rng.uniform(days * 0.1, days), rng.uniform(11, 20)), c, rng.choice(merchants), amt,
                  rng.choice(["PAYMENT", "UPI", "NEFT"]), p["city"], p["device"], 0, kind)  # fmt: skip

    # ---- fraud scenarios
    n_target = int(len(w.rows) * fraud_rate)
    made = 0
    while made < n_target:
        v = rng.choice(custs)
        p = profile[v]
        ts = w.t0 + rng.uniform(days * 0.1, days) * DAY
        sc = rng.choice(list(FRAUD_SCENARIOS), p=list(FRAUD_P))
        if sc == "collect_request":
            w.pay(
                ts,
                v,
                rng.choice(fraudsters),
                float(rng.uniform(5_000, 49_999)),
                "UPI",
                p["city"],
                p["device"],
                1,
                sc,
            )
            made += 1
        elif sc == "qr_scam":
            fr = rng.choice(fraudsters)
            for i in range(int(rng.integers(2, 5))):
                w.pay(
                    ts + i * rng.uniform(40, 200),
                    v,
                    fr,
                    float(rng.uniform(2_000, 20_000)),
                    "UPI",
                    p["city"],
                    p["device"],
                    1,
                    sc,
                )
                made += 1
        elif sc == "remote_access":
            dev = f"dev-anydesk-{rng.integers(1e9)}"
            night = (
                w.t0 + int((ts - w.t0) // DAY) * DAY + rng.uniform(19.5, 23.5) * 3600
            )  # 01:00-05:00 IST
            bal = w.balances[v]
            for i in range(int(rng.integers(1, 4))):
                amt = bal * rng.uniform(0.3, 0.6) if i else bal * rng.uniform(0.5, 0.95)
                w.pay(
                    night + i * rng.uniform(60, 400),
                    v,
                    rng.choice(mules + fraudsters),
                    amt,
                    rng.choice(["IMPS", "UPI"]),
                    rng.choice(FRAUD_CITIES),
                    dev,
                    1,
                    sc,
                )
                made += 1
        elif sc == "mule_ring":
            k = int(rng.integers(0, n_mule_rings))
            ring = [
                m
                for m in mules
                if m.startswith("MU") and (int(m[2:]) - w.id_offset) // 10 == k
            ]
            agg = aggregators[k]
            for i in range(int(rng.integers(3, 8))):
                vi = rng.choice(custs)
                m = rng.choice(ring)
                w.pay(
                    ts + i * rng.uniform(300, 3600),
                    vi,
                    m,
                    float(rng.uniform(3_000, 45_000)),
                    "UPI",
                    profile[vi]["city"],
                    profile[vi]["device"],
                    1,
                    sc,
                )
                made += 1
            for m in ring:  # pass-through within hours
                if w.balances[m] > 500:
                    w.pay(
                        ts + rng.uniform(4, 10) * 3600,
                        m,
                        agg,
                        w.balances[m] * 0.97,
                        "IMPS",
                        "Noida",
                        f"dev-{m}",
                        1,
                        sc,
                    )
                    made += 1
            w.pay(
                ts + rng.uniform(10, 20) * 3600,
                agg,
                w.acct("CASH", k),
                w.balances[agg] * 0.95,
                "CASH_OUT",
                "Jamtara",
                f"dev-{agg}",
                1,
                sc,
            )
            made += 1
        elif (
            sc == "account_takeover"
        ):  # SIM swap: attacker's phone, attacker's city, office hours
            dev = f"dev-simswap-{rng.integers(1e9)}"
            city = rng.choice([x for x in CITIES + FRAUD_CITIES if x != p["city"]])
            bal = w.balances[v]
            for i in range(int(rng.integers(1, 4))):
                w.pay(ts + i * rng.uniform(120, 900), v, rng.choice(mules + fraudsters),
                      bal * (rng.uniform(0.4, 0.8) if i == 0 else rng.uniform(0.2, 0.5)),
                      rng.choice(["IMPS", "UPI", "NEFT"]), city, dev, 1, sc)  # fmt: skip
                made += 1
        elif (
            sc == "structuring"
        ):  # funded once, then split into just-below-threshold payments
            src = w.acct("ST", made)
            w.created[src] = ts - float(rng.uniform(1, 20)) * DAY
            w.balances[src] = float(rng.uniform(2_00_000, 6_00_000))
            for i in range(int(rng.integers(4, 9))):
                w.pay(ts + i * rng.uniform(300, 1800), src, rng.choice(mules + custs),
                      float(rng.uniform(45_000, 49_999)) if rng.random() < 0.7 else float(rng.choice([40_000, 45_000, 49_000])),
                      rng.choice(["IMPS", "UPI", "NEFT"]), rng.choice(CITIES), f"dev-{src}", 1, sc)  # fmt: skip
                made += 1
        elif (
            sc == "investment_scam"
        ):  # victim's own device and city: only the payee and the trend give it away
            fr = rng.choice(fraudsters)
            amt = float(rng.uniform(1_000, 5_000))
            for i in range(int(rng.integers(3, 7))):
                w.pay(ts + i * rng.uniform(0.5, 2.5) * DAY, v, fr, amt, rng.choice(["UPI", "IMPS"]),
                      p["city"], p["device"], 1, sc)  # fmt: skip
                amt *= float(rng.uniform(1.8, 3.0))
                made += 1
        else:  # circular
            a, b, c = rng.choice(custs, size=3, replace=False)
            amt = float(rng.uniform(50_000, 3_00_000))
            for i, (s, r) in enumerate(((a, b), (b, c), (c, a))):
                w.balances[s] += amt  # layering funds appear from outside
                w.pay(
                    ts + i * 1800,
                    s,
                    r,
                    amt * (0.99**i),
                    "NEFT",
                    profile[s]["city"],
                    profile[s]["device"],
                    1,
                    sc,
                )
                made += 1

    df = pd.DataFrame(w.rows).sort_values("ts", kind="stable").reset_index(drop=True)
    meta = {
        "blacklist": sorted(blacklist),
        "mules": mules,
        "aggregators": aggregators,
        "fraudsters": fraudsters,
        "created": {k: v for k, v in w.created.items()},
        "customers": custs,
        "merchants": merchants,
        "final_balances": w.balances,
    }
    return df, meta


def generate_multi(
    worlds: list[tuple[int, int]], seed: int = 7
) -> tuple[pd.DataFrame, dict]:
    """Several banks of different size and history length, ending on the same day, in ONE training set.
    Graph features (in-degree, fan-in, hops) scale with network size and history window; a model trained on a
    single world learns cut-offs for that scale only (it failed the golden set on a world of another size)."""
    t_end = 1_754_000_000.0 + max(d for _, d in worlds) * DAY
    frames, meta = [], {"blacklist": [], "created": {}, "mules": []}
    for j, (customers, days) in enumerate(worlds):
        df, m = generate(
            customers, days, seed=seed + j, id_offset=j * 10**8, t_end=t_end
        )
        frames.append(df)
        meta["blacklist"] += m["blacklist"]
        meta["created"] |= m["created"]
        meta["mules"] += m["mules"]
    out = pd.concat(frames).sort_values("ts", kind="stable").reset_index(drop=True)
    return out, meta


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--customers", type=int, default=2000)
    ap.add_argument("--days", type=int, default=30)
    ap.add_argument("--out", default="data/processed/synth_upi.parquet")
    ap.add_argument("--seed", type=int, default=7)
    ap.add_argument(
        "--worlds",
        default="",
        help="multi-world training set, e.g. 1000x20,2000x30,4000x45 (customers x days)",
    )
    a = ap.parse_args()
    if a.worlds:
        spec = [tuple(int(v) for v in w.split("x")) for w in a.worlds.split(",")]
        df, meta = generate_multi([(c, d) for c, d in spec], seed=a.seed)
    else:
        df, meta = generate(a.customers, a.days, seed=a.seed)
    Path(a.out).parent.mkdir(parents=True, exist_ok=True)
    df.to_parquet(a.out, index=False)
    # metadata (blacklist, account opening dates) must travel WITH the data it describes
    import json

    Path(a.out).with_name(Path(a.out).stem + "_meta.json").write_text(
        json.dumps(
            {
                "blacklist": meta["blacklist"],
                "created": meta["created"],
                "mules": meta["mules"],
            }
        )
    )
    print(
        f"wrote {len(df):,} rows ({df.is_fraud.mean():.2%} fraud) to {a.out}; "
        f"{len(meta['blacklist'])} blacklisted aggregators"
        + (f" ({a.worlds} worlds)" if a.worlds else "")
    )


if __name__ == "__main__":
    main()

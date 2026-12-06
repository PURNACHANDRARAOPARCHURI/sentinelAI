"""Internal staff assistant ("chatbot") for analysts and admins: look up a customer thoroughly.

Design for a bank (customer data is confidential):
* RETRIEVAL IS DETERMINISTIC. Identifiers (account no, mobile, e-mail, transaction id, name) and the intent
  are parsed with fixed rules and served by fixed, read-only, parameterised queries. The LLM never writes SQL
  and never chooses what to fetch -> no prompt-injection path to other customers' data, no writes.
* LOCAL MODEL ONLY. The optional narrative summary is written by the on-premise model (llama.cpp); the
  third-party chain (Grok / remote) is never used here because the context contains personal data.
  If the local model is down, a template summary is returned - the facts (cards) are always there.
* ROLE-BASED MASKING. Analysts see masked e-mail / mobile; admins see them in full. Account numbers are
  visible to staff (they need them to investigate), as in the rest of the console.
* EVERY LOOKUP IS AUDITED (who looked at which customer, with the masked query), as banks are required to.
"""

from __future__ import annotations

import asyncio
import json
import re
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import structlog
from sqlalchemy import func, or_, select

from app.core.contacts import ACCOUNT_RE, InvalidPhone, mask_email, mask_phone, normalize_phone
from app.core.pii import mask_text
from app.core.security import Principal
from app.db.models import (
    Account,
    AccountGraphFeatures,
    AuditLog,
    CustomerProfile,
    Notification,
    ReviewCase,
    Transaction,
    User,
)
from app.services.persistence import audit

log = structlog.get_logger()

_ACCT_IN_TEXT = re.compile(r"\b[A-Z]{2}\d{10}\b")
_EMAIL_IN_TEXT = re.compile(r"\b[\w.+-]+@[\w-]+\.[\w.-]+\b")
_PHONE_IN_TEXT = re.compile(r"(?:\+?91[\s-]?)?(?<!\d)[6-9]\d{4}[\s-]?\d{5}(?!\d)")
_UUID_IN_TEXT = re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.I)
_NAME_HINT = re.compile(
    r"\b(?:customer|client|user|holder|details of|about|named|name|for|of)\s+([A-Za-z][A-Za-z .'-]{1,60})",
    re.I,
)
_NAME_LEAD = re.compile(r"^(?:(?:the|a|customer|client|user|holder|named|name)\s+)+", re.I)
_BARE_NAME = re.compile(r"[A-Za-z][A-Za-z.'-]*(?: [A-Za-z][A-Za-z.'-]*){0,2}")
_GREETING = re.compile(
    r"^\W*(?:hi|hii|hello|hey|help|thanks|thank you|good (?:morning|afternoon|evening)|what can you do)\b[\s\w]{0,20}\W*$",
    re.I,
)
# bank-wide question (no customer named): answered with fixed, read-only counts
_OVERVIEW = re.compile(
    r"\b(?:how many|how much|today|overview|summary|stats|statistics|total|count|pending|queue|open cases|"
    r"held|blocked|flagged|bank|overall|all customers|applications?)\b",
    re.I,
)
INTENTS = {
    "transactions": ("transaction", "txn", "payment", "history", "statement", "transfer", "recent"),
    "risk": ("risk", "fraud", "score", "suspicious", "flag", "mule", "blocked", "alert"),
    "cases": ("case", "review", "queue", "held", "decision", "approve", "decline"),
    "logins": ("login", "logins", "sign-in", "signin", "access", "device", "session"),
    "accounts": ("account", "balance", "accounts"),
    "kyc": ("kyc", "pan", "aadhaar", "address", "profile", "nominee", "dob", "birth"),
    "usage": ("device", "location", "city", "where"),
}
HELP = (
    "Ask about a customer using an account number (e.g. SB0000000000), mobile number, e-mail, "
    "transaction id or name - e.g. 'show customer SB0000000000', 'recent transactions of 9876500001', "
    "'risk summary for asha'. For bank-wide figures ask e.g. 'how many payments were held today'."
)


def parse(message: str) -> dict[str, Any]:
    m = message.strip()
    ids: dict[str, Any] = {
        "accounts": sorted(set(_ACCT_IN_TEXT.findall(m.upper()))),
        "emails": sorted({e.lower() for e in _EMAIL_IN_TEXT.findall(m)}),
        "phones": [],
        "txn_ids": sorted({u.lower() for u in _UUID_IN_TEXT.findall(m)}),
        "name": None,
    }
    for raw in _PHONE_IN_TEXT.findall(m):
        try:
            ids["phones"].append(normalize_phone(raw))
        except InvalidPhone:
            pass
    if not any(ids[k] for k in ("accounts", "emails", "phones", "txn_ids")):
        hint = _NAME_HINT.search(m)
        if hint:
            name = re.split(
                r"\b(?:transactions?|risk|cases?|logins?|accounts?|balance|history)\b",
                hint.group(1),
                flags=re.I,
            )[0]
            ids["name"] = _NAME_LEAD.sub("", name.strip(" .?")).strip() or None
        elif _BARE_NAME.fullmatch(m.strip(" .?")) and not _GREETING.match(m) and not _OVERVIEW.search(m):
            ids["name"] = m.strip(" .?")  # just a name, e.g. "asha" / "asha customer"
    low = m.lower()
    intents = [k for k, words in INTENTS.items() if any(w in low for w in words)] or ["profile"]
    return {
        "ids": ids,
        "intents": intents,
        "greeting": bool(_GREETING.match(m)),
        "overview": bool(_OVERVIEW.search(m)),
    }


async def _overview(s: Any, p: Principal) -> str:
    """Bank-wide figures for the last 24 hours. Counts only - no customer data."""
    since = datetime.now(UTC) - timedelta(hours=24)
    recent = Transaction.ts >= since
    total, value = (
        await s.execute(select(func.count(), func.coalesce(func.sum(Transaction.amount), 0)).where(recent))
    ).one()
    by_decision = dict(
        (
            await s.execute(
                select(Transaction.decision, func.count()).where(recent).group_by(Transaction.decision)
            )
        ).all()
    )
    by_status = dict(
        (
            await s.execute(
                select(Transaction.status, func.count()).where(recent).group_by(Transaction.status)
            )
        ).all()
    )
    open_cases = (
        await s.execute(select(func.count()).select_from(ReviewCase).where(ReviewCase.status == "open"))
    ).scalar_one()
    parts = [
        f"Bank-wide, last 24 hours: {int(total)} payments worth Rs.{float(value):,.0f} - "
        f"{by_decision.get('APPROVE', 0)} approved, {by_decision.get('STEP_UP', 0)} sent for OTP, "
        f"{by_decision.get('REVIEW', 0)} sent for review.",
        f"Currently {by_status.get('HELD_FOR_REVIEW', 0)} of them held for review and "
        f"{by_status.get('BLOCKED', 0)} blocked.",
        f"Open review cases (all time): {int(open_cases)}.",
    ]
    if p.role == "admin":
        apps = (
            await s.execute(
                select(func.count()).select_from(CustomerProfile).where(CustomerProfile.status == "pending")
            )
        ).scalar_one()
        staff = (
            await s.execute(
                select(func.count())
                .select_from(User)
                .where(User.requested_role.is_not(None), User.approval_status == "pending")
            )
        ).scalar_one()
        parts.append(
            f"Waiting for your approval: {int(apps)} account application(s), {int(staff)} staff request(s)."
        )
    return " ".join(parts)


def _contact(p: Principal, email: str | None, phone: str | None) -> dict[str, str | None]:
    if p.role == "admin":
        return {"email": email, "phone": phone}
    return {"email": mask_email(email), "phone": mask_phone(phone)}


async def _find_customers(s: Any, ids: dict[str, Any]) -> list[User]:
    conds = []
    if ids["accounts"]:
        owners = select(Account.user_id).where(Account.account_no.in_(ids["accounts"]))
        conds.append(User.id.in_(owners))
    if ids["emails"]:
        conds.append(User.email.in_(ids["emails"]))
    if ids["phones"]:
        conds.append(User.phone.in_(ids["phones"]))
    if ids["txn_ids"]:
        tids = [uuid.UUID(t) for t in ids["txn_ids"]]
        senders = select(Transaction.sender_acct).where(Transaction.id.in_(tids))
        conds.append(User.id.in_(select(Account.user_id).where(Account.account_no.in_(senders))))
    if ids["name"] and len(ids["name"]) >= 2:
        conds.append(User.full_name.ilike(f"%{ids['name']}%"))
    if not conds:
        return []
    holders = select(Account.user_id).where(Account.user_id.is_not(None))
    q = (
        select(User)
        .where(or_(User.role == "customer", User.id.in_(holders)), or_(*conds))
        .order_by(User.full_name)
        .limit(6)
    )
    return list((await s.execute(q)).scalars())


async def _customer_report(s: Any, p: Principal, u: User, intents: list[str]) -> dict[str, Any]:
    accts = list((await s.execute(select(Account).where(Account.user_id == u.id))).scalars())
    nos = [a.account_no for a in accts]
    since = datetime.now(UTC) - timedelta(days=30)
    report: dict[str, Any] = {
        "customer": {
            "user_id": str(u.id),
            "name": u.full_name,
            **_contact(p, u.email, u.phone),
            "phone_verified": bool(u.phone_verified),
            "active": bool(u.is_active),
            "customer_since": u.created_at.date().isoformat() if u.created_at else None,
        },
        "accounts": [
            {
                "account_no": a.account_no,
                "balance_rs": float(a.balance),
                "status": a.status,
                "blacklisted": bool(a.is_blacklisted),
            }
            for a in accts
        ],
    }
    prof = await s.get(CustomerProfile, u.id)
    if prof is not None:
        report["kyc"] = {
            "application_status": prof.status,
            "account_type": prof.account_type,
            "date_of_birth": prof.date_of_birth.isoformat() if prof.date_of_birth else None,
            "gender": prof.gender,
            "occupation": prof.occupation,
            "annual_income": prof.annual_income,
            "city": prof.city,
            "state": prof.state,
            "pincode": prof.pincode
            if p.role == "admin"
            else (prof.pincode[:3] + "XXX" if prof.pincode else None),
            "address": (
                ", ".join(x for x in (prof.address_line1, prof.address_line2) if x)
                if p.role == "admin"
                else None
            ),
            "pan": f"XXXXXX{prof.pan_last4}" if prof.pan_last4 else None,
            "aadhaar": f"XXXX XXXX {prof.aadhaar_last4}" if prof.aadhaar_last4 else None,
            "nominee": f"{prof.nominee_name} ({prof.nominee_relation})" if prof.nominee_name else None,
            "submitted_at": prof.submitted_at.isoformat(timespec="minutes") if prof.submitted_at else None,
            "reject_reason": prof.reject_reason,
        }
    if u.role != "customer":
        report["customer"]["staff_member"] = u.role  # employee with a personal account
    if not nos:
        return report
    devices = (
        await s.execute(
            select(Transaction.device_id, func.count())
            .where(Transaction.sender_acct.in_(nos), Transaction.device_id.is_not(None))
            .group_by(Transaction.device_id)
            .order_by(func.count().desc())
            .limit(5)
        )
    ).all()
    places = (
        await s.execute(
            select(Transaction.location, func.count())
            .where(Transaction.sender_acct.in_(nos), Transaction.location.is_not(None))
            .group_by(Transaction.location)
            .order_by(func.count().desc())
            .limit(5)
        )
    ).all()
    report["usage"] = {
        "devices": [{"device": d, "payments": int(n)} for d, n in devices],
        "locations": [{"location": loc, "payments": int(n)} for loc, n in places],
    }
    alerts = (
        await s.execute(
            select(Notification)
            .where(Notification.user_id == u.id, Notification.channel == "in_app")
            .order_by(Notification.created_at.desc())
            .limit(5)
        )
    ).scalars()
    report["alerts"] = [
        {"subject": n.subject, "at": n.created_at.isoformat(timespec="minutes") if n.created_at else None}
        for n in alerts
    ]
    agg = (
        await s.execute(
            select(
                func.count(),
                func.coalesce(func.sum(Transaction.amount), 0),
                func.coalesce(func.avg(Transaction.final_score), 0),
                func.coalesce(func.max(Transaction.final_score), 0),
            ).where(Transaction.sender_acct.in_(nos), Transaction.ts >= since)
        )
    ).one()
    by_decision = dict(
        (
            await s.execute(
                select(Transaction.decision, func.count())
                .where(Transaction.sender_acct.in_(nos), Transaction.ts >= since)
                .group_by(Transaction.decision)
            )
        ).all()
    )
    by_status = dict(
        (
            await s.execute(
                select(Transaction.status, func.count())
                .where(Transaction.sender_acct.in_(nos), Transaction.ts >= since)
                .group_by(Transaction.status)
            )
        ).all()
    )
    risky_payees = (
        await s.execute(
            select(
                Transaction.receiver_acct,
                AccountGraphFeatures.mule_score,
                AccountGraphFeatures.hops_to_blacklist,
            )
            .join(AccountGraphFeatures, AccountGraphFeatures.account_no == Transaction.receiver_acct)
            .where(
                Transaction.sender_acct.in_(nos),
                or_(AccountGraphFeatures.mule_score > 0.5, AccountGraphFeatures.hops_to_blacklist <= 1),
            )
            .distinct()
            .limit(5)
        )
    ).all()
    report["risk_30d"] = {
        "transactions": int(agg[0]),
        "total_rs": float(agg[1]),
        "avg_score": round(float(agg[2]), 3),
        "max_score": round(float(agg[3]), 3),
        "by_decision": by_decision,
        "by_status": by_status,
        "risky_payees": [
            {"account_no": r[0], "mule_score": round(float(r[1] or 0), 2), "hops_to_blacklist": r[2]}
            for r in risky_payees
        ],
    }
    if "transactions" in intents or "profile" in intents or "risk" in intents:
        rows = (
            await s.execute(
                select(Transaction)
                .where(Transaction.sender_acct.in_(nos))
                .order_by(Transaction.ts.desc())
                .limit(10)
            )
        ).scalars()
        report["recent_transactions"] = [
            {
                "txn_id": str(t.id),
                "ts": t.ts.isoformat(timespec="minutes"),
                "amount_rs": float(t.amount),
                "type": t.type,
                "to": t.receiver_acct,
                "decision": t.decision,
                "score": round(t.final_score, 3),
                "status": t.status,
            }
            for t in rows
        ]
    if "cases" in intents or "risk" in intents or "profile" in intents:
        cases = (
            await s.execute(
                select(ReviewCase, Transaction)
                .join(Transaction, Transaction.id == ReviewCase.txn_id)
                .where(Transaction.sender_acct.in_(nos))
                .order_by(ReviewCase.created_at.desc())
                .limit(5)
            )
        ).all()
        report["cases"] = [
            {
                "case_id": str(c.id),
                "status": c.status,
                "priority": round(c.priority, 3),
                "amount_rs": float(t.amount),
                "to": t.receiver_acct,
                "txn_status": t.status,
            }
            for c, t in cases
        ]
    if "logins" in intents:
        logs = (
            await s.execute(
                select(AuditLog)
                .where(
                    AuditLog.entity == f"user:{u.id}",
                    AuditLog.action.in_(("login", "phone_verified", "register")),
                )
                .order_by(AuditLog.ts.desc())
                .limit(8)
            )
        ).scalars()
        report["logins"] = [
            {"ts": a.ts.isoformat(timespec="minutes"), "action": a.action, **(a.details or {})} for a in logs
        ]
    return report


def template_summary(reports: list[dict[str, Any]]) -> str:
    if not reports:
        return "No matching customer found. " + HELP
    if len(reports) > 1:
        names = ", ".join(r["customer"]["name"] for r in reports)
        return f"{len(reports)} customers match ({names}). Refine the query with an account number or mobile."
    r = reports[0]
    c, rk = r["customer"], r.get("risk_30d") or {}
    accts = ", ".join(f"{a['account_no']} (Rs.{a['balance_rs']:,.0f}, {a['status']})" for a in r["accounts"])
    parts = [f"{c['name']}: accounts {accts or 'none'}."]
    if rk:
        held = rk["by_status"].get("HELD_FOR_REVIEW", 0)
        blocked = rk["by_status"].get("BLOCKED", 0)
        parts.append(
            f"Last 30 days: {rk['transactions']} payments, Rs.{rk['total_rs']:,.0f}, max risk {rk['max_score']}, "
            f"{held} held for review, {blocked} blocked."
        )
        if rk["risky_payees"]:
            parts.append(f"Paid {len(rk['risky_payees'])} high-risk counterparty account(s).")
    if r.get("cases"):
        open_n = sum(1 for x in r["cases"] if x["status"] == "open")
        parts.append(f"{len(r['cases'])} review case(s), {open_n} open.")
    return " ".join(parts)


def _band(rs: float | None) -> str | None:
    if rs is None:
        return None
    from app.features.features import amount_band

    return amount_band(float(rs))


def deidentify(reports: list[dict[str, Any]]) -> dict[str, Any]:
    """What a THIRD-PARTY model may see about customers: no names, contacts, account numbers, ids, addresses,
    PAN/Aadhaar or exact amounts - only bands, counts, scores, decisions and statuses. Customers become
    'Customer 1..n'. (The full facts stay on the bank's server and are shown to staff as cards.)"""
    out = []
    for i, r in enumerate(reports, 1):
        rk = r.get("risk_30d") or {}
        kyc = r.get("kyc") or {}
        out.append(
            {
                "customer": f"Customer {i}",
                "is_staff_member": bool(r["customer"].get("staff_member")),
                "mobile_verified": r["customer"].get("phone_verified"),
                "accounts": [
                    {
                        "balance_band_rs": _band(a["balance_rs"]),
                        "status": a["status"],
                        "blacklisted": a["blacklisted"],
                    }
                    for a in r.get("accounts", [])
                ],
                "kyc": {
                    k: kyc.get(k)
                    for k in ("application_status", "account_type", "occupation", "annual_income", "state")
                },
                "risk_30d": {
                    "payments": rk.get("transactions"),
                    "value_band_rs": _band(rk.get("total_rs")),
                    "avg_score": rk.get("avg_score"),
                    "max_score": rk.get("max_score"),
                    "by_decision": rk.get("by_decision"),
                    "by_status": rk.get("by_status"),
                    "high_risk_payees": len(rk.get("risky_payees") or []),
                },
                "recent_payments": [
                    {
                        "amount_band_rs": _band(t["amount_rs"]),
                        "type": t["type"],
                        "decision": t["decision"],
                        "score": t["score"],
                        "status": t["status"],
                    }
                    for t in (r.get("recent_transactions") or [])[:8]
                ],
                "cases": [{"status": c["status"], "priority": c["priority"]} for c in (r.get("cases") or [])],
                "devices_used": len((r.get("usage") or {}).get("devices") or []),
                "locations_used": len((r.get("usage") or {}).get("locations") or []),
            }
        )
    return {"customers": out}


SYSTEM = (
    "You are an internal assistant for bank fraud analysts. Answer the analyst's question in at most 4 short "
    "sentences using ONLY the de-identified facts (customers are 'Customer 1', 'Customer 2'; amounts are bands). "
    "Do not invent numbers, names or identifiers. Do not recommend approving or declining - only summarise risk. "
    'Reply as JSON: {"summary": "..."}'
)


async def _llm_summary(
    chain: list[Any], question: str, reports: list[dict[str, Any]], egress: Any
) -> tuple[str | None, str]:
    """Narrative from a THIRD-PARTY model (Gemini / Grok) through the egress privacy gate: de-identified facts, then
    regex + Microsoft Presidio scrub + verification, fail-closed. The reply is Presidio-masked again and dropped
    if it contains anything that looks like an identifier. Returns (text or None, source/reason)."""
    remote = [c for c in chain if getattr(c, "third_party", False)]
    if not remote or not reports:
        return None, "template"
    client = remote[0]
    if client.breaker.is_open:
        return None, "template:llm_unavailable"
    from app.guardrails.guard import guardrails
    from app.llm.client import SummaryExtractor
    from app.llm.egress import EgressBlocked, regex_hits

    try:
        sent = await asyncio.to_thread(
            egress.prepare_payload, {"question": question, **deidentify(reports)}, client.ep.provider
        )
    except EgressBlocked as e:
        return None, f"template:egress_blocked:{e.reason}"
    messages = [
        {"role": "system", "content": SYSTEM},
        {"role": "user", "content": json.dumps(sent.payload, ensure_ascii=False)},
    ]
    ex = SummaryExtractor()
    try:
        async for delta in client.stream(messages):
            ex.feed(delta)
    except Exception as e:  # noqa: BLE001 - template fallback
        log.info("assistant_llm_unavailable", provider=client.ep.provider, error=type(e).__name__)
        return None, "template:llm_unavailable"
    data = ex.parsed()
    text = data.get("summary") if isinstance(data, dict) else None
    if not text:
        return None, "template:llm_bad_output"
    masked, _ = guardrails._presidio_mask(mask_text(text))  # noqa: SLF001 - shared Presidio engine
    if regex_hits(masked):
        return None, "template:output_blocked"
    return masked.strip(), f"{client.ep.provider}"


async def answer(
    a: Any, chain: list[Any], p: Principal, message: str, use_llm: bool = True, egress: Any = None
) -> dict[str, Any]:
    parsed = parse(message)

    async def tx(s: Any) -> tuple[list[dict[str, Any]], str | None]:
        users = await _find_customers(s, parsed["ids"])
        reports = [await _customer_report(s, p, u, parsed["intents"]) for u in users[:3]]
        general = None
        if not users and parsed["overview"]:
            general = await _overview(s, p)
        elif not users and parsed["greeting"]:
            general = "Hello. I look up customers and bank-wide figures from the bank's records. " + HELP
        await audit(
            s,
            p.actor,
            "assistant_lookup",
            "customers:" + ",".join(str(u.id) for u in users[:3]) if users else "customers:none",
            {"query": mask_text(message)[:200], "intents": parsed["intents"], "matches": len(users)},
        )
        return reports, general

    reports, general = await a.db.run(tx)
    exact = general or template_summary(reports)
    text, source = (None, "template")
    if use_llm:
        if egress is None:
            from app.config import get_settings
            from app.guardrails.guard import guardrails
            from app.llm.egress import EgressGuard

            egress = EgressGuard(
                lambda: guardrails.analyzer, require_presidio=get_settings().egress_require_presidio
            )
        text, source = await _llm_summary(chain, message, reports, egress)
    return {
        "answer": text or exact,
        "exact_summary": exact,  # always computed from the bank's own data
        "source": source,
        "intents": parsed["intents"],
        "matches": len(reports),
        "customers": reports,
        "help": None if reports or general else HELP,
    }


def is_account(s: str) -> bool:
    return bool(ACCOUNT_RE.match(s))

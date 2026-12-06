"""Egress privacy gate: the ONLY path by which explanation context may reach a third-party LLM (Grok, any
remote API). Local llama.cpp never goes through here - its data never leaves the server.

Defence in depth, fail-closed:
  1. allow-list projection   only decision, risk score, txn TYPE, amount BAND (never the exact amount),
                             top factor labels, agent name/score/reason, rule reasons, public policy titles.
                             Account numbers, names, device ids, locations, timestamps, txn ids are not even
                             in the projection - nothing to leak.
  2. regex detectors         Indian identifiers: bank account / card numbers, IFSC, UPI VPA, Aadhaar, PAN,
                             +91 mobiles, e-mail, IP, UUID, device ids, masked account tails (XXXX1234)
  3. Microsoft Presidio      NER + pattern recognizers (PERSON, LOCATION, PHONE, EMAIL, CREDIT_CARD,
                             IBAN, IN_PAN, IN_AADHAAR, IN_PASSPORT, IN_VOTER, IN_VEHICLE_REGISTRATION and
                             the Indian banking recognizers registered in app.guardrails.guard)
  4. verification pass       detectors run AGAIN on the redacted payload; any hit -> blocked
  5. fail closed             Presidio not loaded (and egress_require_presidio) -> blocked; any error -> blocked
  6. audit                   event `llm_egress` with provider, redaction counts by entity type and the sha256
                             of the exact bytes sent - never the text itself; Prometheus llm_egress_total
A blocked egress is not an error for the user: the explainer falls back to the local model / template.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import structlog

from app.features.features import amount_band
from app.observability.metrics import LLM_EGRESS

log = structlog.get_logger()

# digit-run boundaries: not part of a longer number like 1,23,45,678 or 12.5 - but a trailing comma or full
# stop that ends a phrase ("mobile 9876543210, email ...") must NOT hide the number
_NB = r"(?<!\d)(?<!\d[,.])"
_NA = r"(?!\d)(?![,.]\d)"

# regex detectors (name -> pattern). Order matters: longer / more specific first.
DETECTORS: list[tuple[str, re.Pattern[str]]] = [
    ("EMAIL", re.compile(r"\b[\w.+-]+@[\w-]+\.[\w.-]+\b")),
    ("IN_UPI_ID", re.compile(r"\b[\w.-]{2,}@[a-zA-Z][\w]{1,}\b")),
    ("UUID", re.compile(r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b")),
    ("IN_IFSC", re.compile(r"\b[A-Z]{4}0[A-Z0-9]{6}\b")),
    ("IN_PAN", re.compile(r"\b[A-Z]{5}\d{4}[A-Z]\b")),
    ("IN_AADHAAR", re.compile(rf"{_NB}\d{{4}}[ -]\d{{4}}[ -]\d{{4}}{_NA}|{_NB}\d{{12}}{_NA}")),
    ("IN_MOBILE", re.compile(rf"{_NB}(?:\+?91[\s-]?)?[6-9]\d{{9}}{_NA}")),
    ("ACCOUNT_OR_CARD", re.compile(rf"{_NB}\d{{9,19}}{_NA}")),
    ("MASKED_ACCOUNT", re.compile(r"\bX{2,}\d{2,6}\b")),
    ("IP_ADDRESS", re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")),
    ("DEVICE_ID", re.compile(r"\b(?:dev|device|imei|android|ios)[-_:][\w-]{3,}\b", re.I)),
    ("ACCOUNT_ID", re.compile(r"\b(?:ACC|ACCT|CUST|MULE|AGG)[-_]?\w*\d\w*\b", re.I)),
]

PRESIDIO_ENTITIES = [
    "PERSON",
    "LOCATION",
    "EMAIL_ADDRESS",
    "PHONE_NUMBER",
    "CREDIT_CARD",
    "IBAN_CODE",
    "IP_ADDRESS",
    "IN_PAN",
    "IN_AADHAAR",
    "IN_PASSPORT",
    "IN_VOTER",
    "IN_VEHICLE_REGISTRATION",
    "IN_UPI_ID",
    "IN_IFSC",
    "IN_BANK_ACCOUNT",
]
# words the system itself generates that spaCy sometimes tags as PERSON/LOCATION - never redact them
SAFE_TERMS = {
    "upi",
    "neft",
    "imps",
    "rtgs",
    "ist",
    "rbi",
    "npci",
    "fatf",
    "fiu-ind",
    "pagerank",
    "otp",
    "rs",
    "behavioral",
    "context",
    "network",
    "rag",
}
MAX_STR = 300  # longer strings are cut: no free-text dumps leave the server


class EgressBlocked(Exception):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass
class EgressResult:
    payload: dict[str, Any]
    redactions: Counter[str] = field(default_factory=Counter)
    sha256: str = ""


def project(ctx: dict[str, Any]) -> dict[str, Any]:
    """Step 1: allow-list. Unknown keys are dropped, the exact amount becomes a band."""
    out: dict[str, Any] = {
        "decision": str(ctx.get("decision", "")),
        "risk_score": round(float(ctx.get("risk_score", 0.0)), 2),
        "type": str(ctx.get("type", "")),
    }
    if "amount_rs" in ctx:
        out["amount_band_rs"] = amount_band(float(ctx["amount_rs"]))
    out["top_factors"] = [str(x)[:MAX_STR] for x in ctx.get("top_factors", [])[:5]]
    out["agents"] = [
        {
            "agent": str(a.get("agent", ""))[:20],
            "score": round(float(a.get("score", 0.0)), 2),
            "reason": str(a.get("reason", ""))[:MAX_STR],
        }
        for a in ctx.get("agents", [])[:4]
    ]
    out["rules"] = [str(r)[:MAX_STR] for r in ctx.get("rules", [])[:3]]
    out["evidence"] = [str(t)[:MAX_STR] for t in ctx.get("evidence", [])[:3] if t]
    return out


def regex_redact(text: str, counts: Counter[str]) -> str:
    for name, rx in DETECTORS:
        text, n = rx.subn(f"<{name}>", text)
        if n:
            counts[name] += n
    return text


def regex_hits(text: str) -> list[str]:
    stripped = re.sub(r"<[A-Z_]+>", " ", text)
    return [name for name, rx in DETECTORS if rx.search(stripped)]


def _strings(o: Any, fn: Callable[[str], str]) -> Any:
    if isinstance(o, str):
        return fn(o)
    if isinstance(o, dict):
        return {k: _strings(v, fn) for k, v in o.items()}
    if isinstance(o, list):
        return [_strings(v, fn) for v in o]
    return o


class EgressGuard:
    def __init__(self, analyzer: Callable[[], Any], require_presidio: bool = True) -> None:
        """`analyzer` returns the shared Presidio AnalyzerEngine (or None if it failed to load)."""
        self._analyzer = analyzer
        self.require_presidio = require_presidio

    def _entities(self, analyzer: Any) -> list[str]:
        # only ask for entities this Presidio build supports (IN_PAN / IN_AADHAAR are not in every version;
        # the regex layer covers them regardless)
        if getattr(self, "_ent_for", None) is not analyzer:
            supported = set(analyzer.get_supported_entities(language="en"))
            self._ents = [e for e in PRESIDIO_ENTITIES if e in supported]
            self._ent_for = analyzer
        return self._ents

    def _presidio_redact(self, text: str, counts: Counter[str], analyzer: Any) -> str:
        res = analyzer.analyze(
            text=text, language="en", entities=self._entities(analyzer), score_threshold=0.5
        )
        for r in sorted(res, key=lambda r: r.start, reverse=True):  # replace right-to-left
            span = text[r.start : r.end]
            if span.strip().lower() in SAFE_TERMS or span.startswith("<"):
                continue
            text = text[: r.start] + f"<{r.entity_type}>" + text[r.end :]
            counts[r.entity_type] += 1
        return text

    def prepare(self, ctx: dict[str, Any], provider: str) -> EgressResult:
        """Explanation context: allow-list projection, then scrub."""
        return self._guarded(lambda: self._prepare(project(ctx), provider), provider)

    def prepare_payload(self, payload: dict[str, Any], provider: str) -> EgressResult:
        """Any other payload (e.g. the staff assistant's de-identified facts): the caller builds the allow-listed
        payload; it gets the same regex + Presidio scrub, verification pass and fail-closed handling."""
        return self._guarded(lambda: self._prepare(payload, provider), provider)

    def _guarded(self, fn: Callable[[], EgressResult], provider: str) -> EgressResult:
        try:
            return fn()
        except EgressBlocked as e:
            LLM_EGRESS.labels(provider, "blocked").inc()
            log.warning("llm_egress_blocked", provider=provider, reason=e.reason)
            raise
        except Exception as e:  # noqa: BLE001 - fail closed on ANY unexpected error
            LLM_EGRESS.labels(provider, "blocked").inc()
            log.error("llm_egress_error", provider=provider, error=type(e).__name__)
            raise EgressBlocked(f"error:{type(e).__name__}") from e

    def _prepare(self, payload: dict[str, Any], provider: str) -> EgressResult:
        analyzer = self._analyzer()
        if analyzer is None and self.require_presidio:
            raise EgressBlocked("presidio_unavailable")
        counts: Counter[str] = Counter()
        payload = _strings(payload, lambda s: regex_redact(s, counts))
        if analyzer is not None:
            payload = _strings(payload, lambda s: self._presidio_redact(s, counts, analyzer))
        # verification pass: nothing that looks like an identifier may remain
        leftovers: list[str] = []
        _strings(payload, lambda s: leftovers.extend(regex_hits(s)) or s)  # type: ignore[func-returns-value]
        if leftovers:
            raise EgressBlocked("residual_pii:" + ",".join(sorted(set(leftovers))))
        body = json.dumps(payload, ensure_ascii=False, sort_keys=True)
        digest = hashlib.sha256(body.encode()).hexdigest()
        LLM_EGRESS.labels(provider, "sent").inc()
        log.info("llm_egress", provider=provider, sha256=digest, redactions=dict(counts), bytes=len(body))
        return EgressResult(payload, counts, digest)

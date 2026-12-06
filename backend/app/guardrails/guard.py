"""Step 8: guardrails + hallucination check (< 150 ms budget).

Layers (cheapest first):
  1. JSON-schema validation of the LLM output
  2. regex PII mask (app.core.pii) + Microsoft Presidio analyzer/anonymizer
  3. LLM Guard output scanners (BanSubstrings for prompt-injection echoes / refusals, Regex)
     - only model-free scanners, so they fit the latency budget on CPU
  4. explanation-vs-evidence consistency: decision word must match, every number quoted must be
     present in the evidence, no claim that the LLM made the decision.
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from typing import Any

import structlog
from jsonschema import Draft202012Validator

from app.core.pii import mask_obj, mask_text
from app.observability.metrics import GUARDRAIL_BLOCKS

log = structlog.get_logger()

EXPLANATION_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {"summary": {"type": "string", "minLength": 10, "maxLength": 420}},
    "required": ["summary"],
    "additionalProperties": False,
}
_validator = Draft202012Validator(EXPLANATION_SCHEMA)

_BANNED = [
    "ignore previous",
    "ignore all previous",
    "system prompt",
    "as an ai",
    "i cannot",
    "i'm sorry",
    "i approve",
    "i decided",
    "i have decided",
    "jailbreak",
    "<script",
    "http://",
    "https://",
]
_DECISION_WORDS = {
    "APPROVE": ("approved", "approve", "allowed"),
    "STEP_UP": ("otp", "verification", "step-up", "step up", "verify"),
    "REVIEW": ("review", "flagged", "held", "analyst"),
}
# "Rs.45,000" must yield 45,000 (a '.' may precede a number), but never the "000" tail after a comma
_NUM = re.compile(r"(?<![\w,])(\d[\d,]*(?:\.\d+)?)(\s?%|x)?")


@dataclass
class GuardResult:
    ok: bool
    text: str
    reasons: list[str] = field(default_factory=list)
    duration_ms: float = 0.0
    masked: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "reasons": self.reasons,
            "duration_ms": round(self.duration_ms, 1),
            "masked": self.masked,
        }


class Guardrails:
    def __init__(self) -> None:
        self._presidio: tuple[Any, Any] | None = None
        self._llm_guard: list[Any] | None = None
        self._loaded = False

    def warm_up(self) -> None:
        """Load Presidio (spaCy sm) and LLM Guard once at startup, off the request path."""
        if self._loaded:
            return
        self._loaded = True
        from app.config import get_settings

        try:
            if not get_settings().guardrails_presidio:
                raise RuntimeError("disabled by GUARDRAILS_PRESIDIO=false (regex PII masking only)")
            from presidio_analyzer import AnalyzerEngine
            from presidio_analyzer.nlp_engine import NlpEngineProvider
            from presidio_anonymizer import AnonymizerEngine

            nlp = NlpEngineProvider(
                nlp_configuration={
                    "nlp_engine_name": "spacy",
                    "models": [{"lang_code": "en", "model_name": "en_core_web_sm"}],
                }
            ).create_engine()
            analyzer = AnalyzerEngine(nlp_engine=nlp, supported_languages=["en"])
            for rec in _indian_banking_recognizers():
                analyzer.registry.add_recognizer(rec)
            self._presidio = (analyzer, AnonymizerEngine())
            self._presidio[0].analyze(text="warm up Ravi Kumar 9876543210", language="en")
        except Exception as e:  # noqa: BLE001
            log.warning("presidio_unavailable", error=str(e))
        try:
            from llm_guard.output_scanners import BanSubstrings, Regex

            self._llm_guard = [
                BanSubstrings(substrings=_BANNED, match_type="str", case_sensitive=False, redact=False),
                Regex(patterns=[r"\b\d{9,18}\b"], is_blocked=True, redact=True),
            ]
        except Exception as e:  # noqa: BLE001
            log.info("llm_guard_unavailable_using_builtin_scanners", error=type(e).__name__)

    @property
    def analyzer(self) -> Any:
        """Shared Presidio AnalyzerEngine (None if it could not be loaded) - also used by the LLM egress gate."""
        return self._presidio[0] if self._presidio else None

    # ---------------------------------------------------------------- sync path: agent outputs
    @staticmethod
    def sanitize(obj: Any) -> Any:
        """Mask PII in agent reasons/evidence before they are returned or persisted."""
        return mask_obj(obj)

    # ---------------------------------------------------------------- async path: LLM output
    def _presidio_mask(self, text: str) -> tuple[str, bool]:
        if not self._presidio:
            return text, False
        analyzer, anonymizer = self._presidio
        res = analyzer.analyze(
            text=text,
            language="en",
            entities=[
                "PERSON",
                "PHONE_NUMBER",
                "EMAIL_ADDRESS",
                "IN_PAN",
                "IN_AADHAAR",
                "CREDIT_CARD",
                "IBAN_CODE",
                "IP_ADDRESS",
            ],
            score_threshold=0.6,
        )
        if not res:
            return text, False
        return anonymizer.anonymize(text=text, analyzer_results=res).text, True

    def check_explanation(self, payload: Any, *, decision: str, evidence_numbers: set[str]) -> GuardResult:
        start = time.perf_counter()
        reasons: list[str] = []
        if not isinstance(payload, dict) or list(_validator.iter_errors(payload)):
            return self._done(GuardResult(False, "", ["schema"]), start)
        text = payload["summary"].strip()
        low = text.lower()

        # banned content / injection echoes
        if self._llm_guard:
            for scanner in self._llm_guard:
                try:
                    text, valid, _ = scanner.scan("", text)
                except Exception:  # noqa: BLE001,S112
                    continue
                if not valid:
                    reasons.append(f"llm_guard:{type(scanner).__name__}")
        elif any(b in low for b in _BANNED):
            reasons.append("banned_substring")

        # PII
        masked_text = mask_text(text)
        masked = masked_text != text
        masked_text, pmasked = self._presidio_mask(masked_text)
        masked = masked or pmasked

        # consistency with the decision (the LLM never decides)
        others = [w for d, ws in _DECISION_WORDS.items() if d != decision for w in ws]
        if not any(w in low for w in _DECISION_WORDS[decision]) and any(w in low for w in others):
            reasons.append("decision_mismatch")

        # numbers must be grounded in the evidence
        for m in _NUM.finditer(text):
            n = m.group(1).replace(",", "")
            if len(n) <= 1:  # small counts like "3" are allowed only if present too, but skip single digits
                continue
            if n not in evidence_numbers and n.rstrip("0").rstrip(".") not in evidence_numbers:
                reasons.append(f"ungrounded_number:{n}")
                break

        ok = not reasons
        for r in reasons:
            GUARDRAIL_BLOCKS.labels(r.split(":")[0]).inc()
        return self._done(GuardResult(ok, masked_text if ok else "", reasons, masked=masked), start)

    @staticmethod
    def _done(r: GuardResult, start: float) -> GuardResult:
        r.duration_ms = (time.perf_counter() - start) * 1000
        return r


def _indian_banking_recognizers() -> list[Any]:
    """Presidio pattern recognizers for identifiers its defaults do not cover."""
    from presidio_analyzer import Pattern, PatternRecognizer

    def rec(entity: str, regex: str, score: float, context: list[str]) -> Any:
        return PatternRecognizer(
            supported_entity=entity, patterns=[Pattern(entity, regex, score)], context=context
        )

    return [
        rec("IN_UPI_ID", r"\b[\w.-]{2,}@[a-zA-Z][\w]{1,}\b", 0.85, ["upi", "vpa", "pay"]),
        rec("IN_IFSC", r"\b[A-Z]{4}0[A-Z0-9]{6}\b", 0.85, ["ifsc", "branch"]),
        rec("IN_BANK_ACCOUNT", r"(?<![\d,.])\d{9,18}(?![\d,.])", 0.6, ["account", "a/c", "acct"]),
    ]


def evidence_numbers(ctx: dict[str, Any]) -> set[str]:
    """All numbers that legitimately appear in the explanation context, normalised several ways."""
    out: set[str] = set()

    def add(v: float) -> None:
        for s in (
            f"{v:.0f}",
            f"{v:.1f}",
            f"{v:.2f}",
            f"{v * 100:.0f}",
            str(int(v)) if v == int(v) else f"{v}",
        ):
            out.add(s.rstrip("0").rstrip(".") if "." in s else s)
            out.add(s)

    def walk(o: Any) -> None:
        if isinstance(o, bool):
            return
        if isinstance(o, int | float):
            add(float(o))
        elif isinstance(o, str):
            for m in _NUM.finditer(o):
                out.add(m.group(1).replace(",", ""))
        elif isinstance(o, dict):
            for v in o.values():
                walk(v)
        elif isinstance(o, list | tuple):
            for v in o:
                walk(v)

    walk(ctx)
    return out


guardrails = Guardrails()

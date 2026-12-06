"""Structured JSON logs (shipped to Loki by promtail) with PII masking."""

from __future__ import annotations

import logging
import sys

import structlog

from app.core.pii import mask_obj

# events whose payload is intentionally shown (mock OTP for the demo)
_UNMASKED_EVENTS = {"mock_otp_issued"}


def _mask_processor(_logger, _name, event_dict):
    if event_dict.get("event") in _UNMASKED_EVENTS:
        return event_dict
    return mask_obj(event_dict)


def configure_logging(level: str = "INFO") -> None:
    logging.basicConfig(stream=sys.stdout, level=level, format="%(message)s")
    structlog.configure(
        processors=[
            structlog.contextvars.merge_contextvars,
            structlog.processors.add_log_level,
            structlog.processors.TimeStamper(fmt="iso", utc=True),
            _mask_processor,
            structlog.processors.format_exc_info,
            structlog.processors.JSONRenderer(),
        ],
        wrapper_class=structlog.make_filtering_bound_logger(logging.getLevelName(level)),
        cache_logger_on_first_use=True,
    )

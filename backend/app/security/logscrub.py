"""PHI/PII log scrubber — logging.Filter applied to all handlers.

Redacts high-risk patterns from any log record before emission:
SSNs, emails, bearer tokens, FHIR resource blobs, and key=value secrets.
Defense-in-depth: application code must still avoid logging PHI; this
filter is the safety net for accidental leakage.
"""

from __future__ import annotations

import logging
import re

_PATTERNS = [
    # US SSN
    (re.compile(r"\b\d{3}-\d{2}-\d{4}\b"), "[REDACTED-SSN]"),
    # Email addresses
    (re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b"), "[REDACTED-EMAIL]"),
    # Bearer / JWT-like tokens
    (re.compile(r"(?i)bearer\s+[A-Za-z0-9._~+/=-]{10,}"), "Bearer [REDACTED-TOKEN]"),
    (re.compile(r"eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}"), "[REDACTED-JWT]"),
    # FHIR resourceType + id pairs (common PHI linkage)
    (re.compile(r'"resourceType"\s*:\s*"Patient"[^}]{0,400}'), '"resourceType":"Patient"...[REDACTED]'),
    # key=value / "key": "value" secrets
    (re.compile(r"(?i)(password|passwd|secret|token|api[_-]?key|ssn|mrn|phone)[\"']?\s*[:=]\s*[\"']?[^\s,\"'}]{4,}"), r"\1=[REDACTED]"),
    # US phone numbers
    (re.compile(r"\b\(?\d{3}\)?[-. ]\d{3}[-. ]\d{4}\b"), "[REDACTED-PHONE]"),
]


def scrub(text: str) -> str:
    for pattern, repl in _PATTERNS:
        text = pattern.sub(repl, text)
    return text


class PhiScrubFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        try:
            record.msg = scrub(str(record.msg))
            if record.args:
                record.args = tuple(
                    scrub(str(a)) if isinstance(a, str) else a for a in record.args
                )
        except Exception:
            pass  # never let the scrubber break logging
        return True


def install(root: logging.Logger | None = None) -> None:
    target = root or logging.getLogger()
    f = PhiScrubFilter()
    for handler in target.handlers:
        if not any(isinstance(x, PhiScrubFilter) for x in handler.filters):
            handler.addFilter(f)

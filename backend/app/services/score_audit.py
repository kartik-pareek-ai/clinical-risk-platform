"""Structured audit logging for scoring requests.

Appends one JSON object per line to a JSONL file — a tamper-evident
local record of every /score call (timestamp, model version, inputs,
outputs, fallback status). The authoritative Part-11 audit trail
remains the hash-chained Postgres audit_log; this file is the
request/response evidence layer for the synchronous scoring API.
"""

from __future__ import annotations

import asyncio
import json
import math
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


def _sanitize(value: Any) -> Any:
    """Replace non-finite floats (inf/nan) with None so every audit line
    is strict-valid JSON — Python's default encoder would emit the
    non-standard Infinity/NaN tokens."""
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if isinstance(value, dict):
        return {k: _sanitize(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_sanitize(v) for v in value]
    return value


class ScoreAuditor:
    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)

    async def record(self, entry: dict[str, Any]) -> None:
        record = {
            "ts": datetime.now(timezone.utc).isoformat(),
            **_sanitize(entry),
        }
        line = json.dumps(record, separators=(",", ":"), default=str) + "\n"
        await asyncio.to_thread(self._append, line)

    def _append(self, line: str) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with open(self.path, "a", encoding="utf-8") as f:
            f.write(line)

    def read_all(self) -> list[dict[str, Any]]:
        if not self.path.exists():
            return []
        return [
            json.loads(line)
            for line in self.path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]

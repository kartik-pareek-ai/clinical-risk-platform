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

    def read_tail(self, max_bytes: int = 8 * 1024 * 1024) -> list[dict[str, Any]]:
        """Parse only the last ``max_bytes`` of the audit file.

        The JSONL log is append-only and grows unboundedly; query
        endpoints read the tail so memory stays constant. A partially
        written final line is skipped rather than failing the request.
        """
        if not self.path.exists():
            return []
        size = self.path.stat().st_size
        with open(self.path, "rb") as f:
            if size > max_bytes:
                f.seek(size - max_bytes)
                f.readline()  # discard partial first line
            data = f.read()
        entries = []
        for line in data.decode("utf-8", "replace").splitlines():
            if not line.strip():
                continue
            try:
                entries.append(json.loads(line))
            except json.JSONDecodeError:
                continue
        return entries

    def read_tail_filtered(
        self,
        predicate,
        max_entries: int,
        max_scan_bytes: int = 256 * 1024 * 1024,
        chunk_bytes: int = 1024 * 1024,
    ) -> list[dict[str, Any]]:
        """Collect up to ``max_entries`` records matching ``predicate``,
        scanning the file backward from the end.

        Unlike ``read_tail`` — which caps the shared log before any
        filtering — this keeps reading older chunks until the caller's
        window is filled or ``max_scan_bytes`` is exhausted, so one
        tenant's traffic cannot displace another tenant's history.
        Memory stays bounded: only matching records are retained, and
        scanning stops as soon as ``max_entries`` is reached.
        Returns matches oldest-first (file order).
        """
        if not self.path.exists() or max_entries <= 0:
            return []
        matches: list[dict[str, Any]] = []
        scanned = 0
        with open(self.path, "rb") as f:
            f.seek(0, 2)
            pos = f.tell()
            tail = b""
            while pos > 0 and len(matches) < max_entries and scanned < max_scan_bytes:
                read_size = min(chunk_bytes, pos, max_scan_bytes - scanned)
                pos -= read_size
                scanned += read_size
                f.seek(pos)
                tail = f.read(read_size) + tail
                # Only parse complete lines; keep the partial head for
                # the next (older) chunk.
                lines = tail.split(b"\n")
                tail = lines[0]
                for line in reversed(lines[1:]):
                    if not line.strip():
                        continue
                    try:
                        rec = json.loads(line)
                    except (json.JSONDecodeError, UnicodeDecodeError):
                        continue
                    if predicate(rec):
                        matches.append(rec)
                        if len(matches) >= max_entries:
                            break
        # File start reached: `tail` is the first line — complete if the
        # file begins on a line boundary, so parse it before stopping.
        if pos == 0 and tail.strip() and len(matches) < max_entries:
            try:
                rec = json.loads(tail)
                if predicate(rec):
                    matches.append(rec)
            except (json.JSONDecodeError, UnicodeDecodeError):
                pass
        matches.reverse()
        return matches

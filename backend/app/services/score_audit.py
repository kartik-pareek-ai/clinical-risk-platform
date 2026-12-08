"""Append-only scoring evidence, separate from the hash-chained audit log."""

from __future__ import annotations

import asyncio
import hashlib
import json
import math
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Protocol
from uuid import UUID

from app.db.pool import tenant_conn


class ScoreAuditStore(Protocol):
    async def record(self, entry: dict[str, Any]) -> None: ...

    async def page(self, tenant_id: str, limit: int, offset: int, alert_only: bool): ...

    async def recent(self, tenant_id: str, limit: int): ...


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
    """Legacy JSONL storage for compatibility during the migration."""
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
        def private_opener(path, flags):
            return os.open(path, flags | getattr(os, "O_NOFOLLOW", 0), 0o600)

        with open(self.path, "a", encoding="utf-8", opener=private_opener) as f:
            if hasattr(os, "fchmod") and os.fstat(f.fileno()).st_mode & 0o077:
                os.fchmod(f.fileno(), 0o600)
            f.write(line)

    async def page(self, tenant_id: str, limit: int, offset: int, alert_only: bool):
        entries = await asyncio.to_thread(self.read_tail)
        filtered = [
            entry for entry in entries if entry.get("tenant_id") == tenant_id
            and (not alert_only or entry.get("tier_a_alert"))
        ]
        filtered.sort(key=lambda entry: str(entry.get("ts", "")), reverse=True)
        return filtered[offset:offset + limit], len(filtered)

    async def recent(self, tenant_id: str, limit: int):
        return await asyncio.to_thread(
            self.read_tail_filtered, lambda e: e.get("tenant_id") == tenant_id, limit
        )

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


class PostgresScoreAuditor:
    async def record(self, entry: dict[str, Any]) -> None:
        await self.insert({"ts": datetime.now(timezone.utc).isoformat(), **entry})

    async def insert(self, entry: dict[str, Any]) -> None:
        # The same record can be imported twice without changing the feed.
        tenant_id = str(UUID(entry["tenant_id"]))
        ts = datetime.fromisoformat(entry["ts"])
        if ts.utcoffset() is None:
            raise ValueError("audit timestamp must have a timezone")
        payload = json.dumps(_sanitize(entry), sort_keys=True, separators=(",", ":"), default=str)
        async with tenant_conn(tenant_id) as conn:
            await conn.execute(
                """
                INSERT INTO score_audit_entries (tenant_id, recorded_at, alert, record_hash, entry)
                VALUES ($1, $2, $3, $4, $5::jsonb)
                ON CONFLICT (tenant_id, record_hash) DO NOTHING
                """,
                tenant_id, ts, entry.get("tier_a_alert") is True,
                hashlib.sha256(payload.encode()).hexdigest(), payload,
            )

    async def page(self, tenant_id: str, limit: int, offset: int, alert_only: bool):
        # SQL predicate is a constant chosen here, which lets PostgreSQL
        # use the partial index even when using prepared statements.
        condition = "tenant_id = $1 AND alert" if alert_only else "tenant_id = $1"
        async with tenant_conn(tenant_id) as conn:
            row = await conn.fetchrow(
                f"""
                SELECT (SELECT count(*) FROM score_audit_entries WHERE {condition}) AS total,
                       ARRAY(SELECT entry FROM score_audit_entries WHERE {condition}
                             ORDER BY recorded_at DESC, id DESC LIMIT $2 OFFSET $3) AS entries
                """,
                tenant_id, limit, offset,
            )
        return [json.loads(entry) for entry in row["entries"]], row["total"]

    async def recent(self, tenant_id: str, limit: int):
        async with tenant_conn(tenant_id) as conn:
            rows = await conn.fetch(
                """
                SELECT entry FROM score_audit_entries
                WHERE tenant_id = $1 ORDER BY recorded_at DESC, id DESC LIMIT $2
                """,
                tenant_id, limit,
            )
        return [json.loads(row["entry"]) for row in reversed(rows)]

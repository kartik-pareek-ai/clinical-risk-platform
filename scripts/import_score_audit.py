"""Import a legacy scoring JSONL file into Postgres without modifying it."""

import argparse
import asyncio
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))

from app.config import get_settings
from app.db.pool import close_pool, create_pool
from app.services.score_audit import PostgresScoreAuditor


async def run(file: Path) -> None:
    await create_pool(get_settings())
    count = 0
    try:
        auditor = PostgresScoreAuditor()
        with file.open(encoding="utf-8") as source:
            for number, line in enumerate(source, 1):
                if not line.strip():
                    continue
                try:
                    await auditor.insert(json.loads(line))
                except (KeyError, TypeError, ValueError):
                    raise SystemExit(f"Invalid scoring audit record at line {number}") from None
                count += 1
    finally:
        await close_pool()
    print(f"Processed {count} records. Previously imported records were skipped.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("file", type=Path)
    asyncio.run(run(parser.parse_args().file))

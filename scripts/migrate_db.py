"""Apply numbered Postgres migrations with a session lock and checksum ledger."""

import hashlib
import os
import re
import subprocess
from pathlib import Path


MIGRATIONS = Path(__file__).resolve().parents[1] / "backend" / "db" / "migrations"


def migration_hash(path: Path) -> str:
    body = path.read_bytes()
    digest = hashlib.sha256(body)
    # \\ir is relative to the migration itself. Track its bytes too.
    for include in re.findall(rb"(?m)^\\ir ([\w./-]+)[ \t]*$", body):
        digest.update(bytes.fromhex(migration_hash(path.parent / include.decode())))
    return digest.hexdigest()


def main() -> int:
    paths = sorted(MIGRATIONS.glob("*.sql"))
    if not paths or any(not re.fullmatch(r"\d{3}_[a-z0-9_]+\.sql", path.name) for path in paths):
        raise SystemExit("Expected numbered migration files")
    if len({path.name[:3] for path in paths}) != len(paths):
        raise SystemExit("Duplicate migration numbers")
    commands = [
        "SELECT pg_advisory_lock(7342059013650201);",
        """
        CREATE TABLE IF NOT EXISTS public.clinical_schema_migrations (
            name text PRIMARY KEY,
            sha256 text NOT NULL,
            applied_at timestamptz NOT NULL DEFAULT now()
        );
        REVOKE ALL ON public.clinical_schema_migrations FROM PUBLIC, app;
        """,
    ]
    for path in paths:
        name, digest = path.name, migration_hash(path)
        commands.extend([
            f"SELECT EXISTS (SELECT FROM public.clinical_schema_migrations WHERE name = '{name}') AS applied,",
            f"       EXISTS (SELECT FROM public.clinical_schema_migrations WHERE name = '{name}' AND sha256 <> '{digest}') AS changed",
            r"\gset",
            r"\if :changed",
            f"DO $$ BEGIN RAISE EXCEPTION 'Changed migration: {name}'; END $$;",
            r"\endif",
            r"\if :applied",
            f"\\echo Already applied: {name}",
            r"\else",
            f"\\echo Applying: {name}",
            f"\\i {name}",
            f"INSERT INTO public.clinical_schema_migrations (name, sha256) VALUES ('{name}', '{digest}');",
            r"\endif",
        ])
    # Existing SQL files own their transactions. If the client crashes
    # before writing the ledger row, the idempotent script runs again.
    args = ["psql", "-X", "-v", "ON_ERROR_STOP=1"]
    if dsn := os.environ.get("OWNER_DATABASE_URL"):
        args.extend(["--dbname", dsn])
    return subprocess.run(
        args, input="\n".join(commands) + "\n", text=True, cwd=MIGRATIONS, check=False,
    ).returncode


if __name__ == "__main__":
    raise SystemExit(main())

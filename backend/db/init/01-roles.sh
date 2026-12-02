#!/bin/bash
# Role bootstrap — runs as the POSTGRES_USER bootstrap superuser.
# The runtime `app` role is a plain LOGIN role (no SUPERUSER/BYPASSRLS)
# so Postgres RLS actually constrains it.
set -euo pipefail

psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" \
  -v app_password="$POSTGRES_APP_PASSWORD" \
  -v audit_password="$POSTGRES_AUDIT_PASSWORD" <<'SQL'
DO $$
BEGIN
    IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'app') THEN
        CREATE ROLE app LOGIN PASSWORD :'app_password';
    END IF;
    IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'audit_writer') THEN
        CREATE ROLE audit_writer LOGIN PASSWORD :'audit_password';
    END IF;
    IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'phi_reader') THEN
        CREATE ROLE phi_reader LOGIN PASSWORD :'audit_password';
    END IF;
END
$$;

GRANT CONNECT ON DATABASE clinical_risk TO app, audit_writer, phi_reader;
SQL

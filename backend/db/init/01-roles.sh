#!/bin/bash
# Role bootstrap — runs as the POSTGRES_USER bootstrap superuser.
# The runtime `app` role is a plain LOGIN role (no SUPERUSER/BYPASSRLS)
# so Postgres RLS actually constrains it.
set -euo pipefail

psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" \
  -v app_password="$POSTGRES_APP_PASSWORD" \
  -v audit_password="$POSTGRES_AUDIT_PASSWORD" <<'SQL'
-- psql does not interpolate variables inside $$-quoted blocks, so role
-- creation uses conditional SELECT ... \gexec with %L literal quoting.
SELECT format('CREATE ROLE app LOGIN PASSWORD %L', :'app_password')
WHERE NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'app')
\gexec

SELECT format('CREATE ROLE audit_writer LOGIN PASSWORD %L', :'audit_password')
WHERE NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'audit_writer')
\gexec

SELECT format('CREATE ROLE phi_reader LOGIN PASSWORD %L', :'audit_password')
WHERE NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'phi_reader')
\gexec

GRANT CONNECT ON DATABASE clinical_risk TO app, audit_writer, phi_reader;
SQL

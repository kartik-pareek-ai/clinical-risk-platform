-- Role bootstrap for clinical_risk platform.
-- Passwords are injected via POSTGRES_* env at first boot (dev only).
-- In production these roles are provisioned by IaC with secrets from KMS.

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

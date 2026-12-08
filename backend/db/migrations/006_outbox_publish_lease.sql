\set ON_ERROR_STOP on
BEGIN;
\ir ../init/05-outbox-publish-lease.sql
COMMIT;

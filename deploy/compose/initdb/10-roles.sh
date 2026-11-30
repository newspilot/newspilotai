#!/bin/sh
# Runs once, when the database volume is first created. Passwords come from the container environment (.env), never
# from this file. Creates:
# - newspilot_owner: owns the engine's tables and runs migrations;
# - newspilot_app: what the engine connects as (row-level security applies to it);
# - directus: owns Directus's own database.
set -eu

psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" \
  -v owner_pw="$NEWSPILOT_OWNER_PASSWORD" -v app_pw="$NEWSPILOT_APP_PASSWORD" \
  -v directus_pw="$DIRECTUS_DB_PASSWORD" <<'SQL'
CREATE ROLE newspilot_owner LOGIN PASSWORD :'owner_pw';
CREATE ROLE newspilot_app LOGIN PASSWORD :'app_pw' NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE;
CREATE DATABASE newspilot OWNER newspilot_owner;
REVOKE ALL ON DATABASE newspilot FROM PUBLIC;
GRANT CONNECT ON DATABASE newspilot TO newspilot_app;
CREATE ROLE directus LOGIN PASSWORD :'directus_pw' NOSUPERUSER NOCREATEDB NOCREATEROLE;
CREATE DATABASE directus OWNER directus;
REVOKE ALL ON DATABASE directus FROM PUBLIC;
SQL

psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname newspilot <<'SQL'
REVOKE CREATE ON SCHEMA public FROM PUBLIC;
ALTER SCHEMA public OWNER TO newspilot_owner;
SQL

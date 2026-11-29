# SPDX-License-Identifier: AGPL-3.0-only
"""The built-in website: each site's domain, so a request can be matched to its site.

- tenants.domain: the site's public host name, for example news.example.com (lower case, no scheme). Unique, so a
  domain always belongs to exactly one site.
- newspilot_tenant_for_domain(): finds the site for a request's host without letting the application role read
  other tenants' rows (SECURITY DEFINER, like newspilot_tenant_id). It only answers for active sites.

Revision ID: 0013
Revises: 0012
"""

from __future__ import annotations

from alembic import context, op

from newspilot.config import validate_role_name

revision = "0013"
down_revision = "0012"
branch_labels = None
depends_on = None


def upgrade() -> None:
    app = validate_role_name(context.config.attributes["app_role"])
    op.execute(f"""
    ALTER TABLE tenants ADD COLUMN domain text;
    ALTER TABLE tenants ADD CONSTRAINT uq_tenants_domain UNIQUE (domain);
    ALTER TABLE tenants ADD CONSTRAINT ck_tenants_domain_format
        CHECK (domain IS NULL OR domain ~ '^([a-z0-9]([a-z0-9-]{{0,61}}[a-z0-9])?\\.)+[a-z]{{2,63}}$');
    GRANT UPDATE (domain) ON tenants TO {app};

    CREATE FUNCTION newspilot_tenant_for_domain(p_domain text) RETURNS uuid
        LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, public
        AS $$ SELECT id FROM tenants WHERE domain = lower(p_domain) AND status = 'active' $$;
    REVOKE ALL ON FUNCTION newspilot_tenant_for_domain(text) FROM PUBLIC;
    GRANT EXECUTE ON FUNCTION newspilot_tenant_for_domain(text) TO {app};
    """)


def downgrade() -> None:
    op.execute("""
    DROP FUNCTION IF EXISTS newspilot_tenant_for_domain(text);
    ALTER TABLE tenants DROP CONSTRAINT IF EXISTS ck_tenants_domain_format;
    ALTER TABLE tenants DROP CONSTRAINT IF EXISTS uq_tenants_domain;
    ALTER TABLE tenants DROP COLUMN IF EXISTS domain;
    """)

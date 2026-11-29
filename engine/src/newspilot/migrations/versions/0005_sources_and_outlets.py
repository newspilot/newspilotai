# SPDX-License-Identifier: AGPL-3.0-only
"""Sources (feeds a site watches), outlet rules, and where each lead came from.

- sources: feeds to scout, with conditional-request state and failure counts.
- outlet_rules: per-domain decisions. "block" means never use the outlet. "link_only" means it can be a lead and be
  cited and linked, but its text is never fetched or used (for paywalls and text-and-data-mining opt-outs).
  "allow" marks a trusted outlet. A rule for example.com also covers its subdomains; the most specific rule wins.
- leads gain source_id, published_at, outlet and link_only.

Revision ID: 0005
Revises: 0004
"""

from __future__ import annotations

from alembic import context, op

from newspilot.config import validate_role_name

revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None


# A lower-case host name with at least one dot: labels of letters, digits and inner hyphens.
LABEL = r"[a-z0-9]([a-z0-9-]*[a-z0-9])?"
DOMAIN_PATTERN = rf"^{LABEL}(\.{LABEL})+$"


def upgrade() -> None:
    app = validate_role_name(context.config.attributes["app_role"])
    op.execute(f"""
    CREATE TABLE sources (
        id                   uuid PRIMARY KEY DEFAULT gen_random_uuid(),
        tenant_id            uuid NOT NULL REFERENCES tenants (id),
        url                  text NOT NULL,
        name                 text,
        kind                 varchar(16) NOT NULL DEFAULT 'feed',
        enabled              boolean NOT NULL DEFAULT true,
        etag                 text,
        last_modified        text,
        last_fetched_at      timestamptz,
        last_status          varchar(40),
        last_error           text,
        consecutive_failures integer NOT NULL DEFAULT 0,
        created_at           timestamptz NOT NULL DEFAULT now(),
        updated_at           timestamptz NOT NULL DEFAULT now(),
        CONSTRAINT uq_sources_tenant_url UNIQUE (tenant_id, url),
        CONSTRAINT uq_sources_tenant_id UNIQUE (tenant_id, id),
        CONSTRAINT ck_sources_kind_valid CHECK (kind IN ('feed')),
        CONSTRAINT ck_sources_url_web CHECK (url ~ '^https?://')
    );

    CREATE TABLE outlet_rules (
        tenant_id  uuid NOT NULL REFERENCES tenants (id),
        domain     varchar(253) NOT NULL,
        rule       varchar(16) NOT NULL,
        note       text,
        updated_by text NOT NULL,
        created_at timestamptz NOT NULL DEFAULT now(),
        updated_at timestamptz NOT NULL DEFAULT now(),
        CONSTRAINT pk_outlet_rules PRIMARY KEY (tenant_id, domain),
        CONSTRAINT ck_outlet_rules_rule_valid CHECK (rule IN ('allow', 'block', 'link_only')),
        CONSTRAINT ck_outlet_rules_domain_format CHECK (domain ~ '{DOMAIN_PATTERN}')
    );

    ALTER TABLE leads
        ADD COLUMN source_id uuid,
        ADD COLUMN published_at timestamptz,
        ADD COLUMN outlet varchar(253),
        ADD COLUMN link_only boolean NOT NULL DEFAULT false,
        ADD CONSTRAINT fk_leads_source FOREIGN KEY (tenant_id, source_id) REFERENCES sources (tenant_id, id)
            ON DELETE SET NULL (source_id);
    CREATE INDEX ix_leads_tenant_created ON leads (tenant_id, created_at DESC);
    """)
    for table in ("sources", "outlet_rules"):
        op.execute(f"""
        ALTER TABLE {table} ENABLE ROW LEVEL SECURITY;
        ALTER TABLE {table} FORCE ROW LEVEL SECURITY;
        CREATE POLICY tenant_isolation ON {table}
            USING (tenant_id = newspilot_current_tenant())
            WITH CHECK (tenant_id = newspilot_current_tenant());
        GRANT SELECT, INSERT, UPDATE, DELETE ON {table} TO {app};
        """)


def downgrade() -> None:
    op.execute("""
    ALTER TABLE leads DROP CONSTRAINT IF EXISTS fk_leads_source,
        DROP COLUMN IF EXISTS link_only, DROP COLUMN IF EXISTS outlet,
        DROP COLUMN IF EXISTS published_at, DROP COLUMN IF EXISTS source_id;
    DROP INDEX IF EXISTS ix_leads_tenant_created;
    DROP TABLE IF EXISTS outlet_rules, sources CASCADE;
    """)

# SPDX-License-Identifier: AGPL-3.0-only
"""Research: the sources gathered for a lead before drafting.

- research_sources: one row per source of a lead. role is "original" (the report the lead came from), "related"
  (other coverage) or "official" (an outlet the site marked "allow"). link_only sources are kept as citations, and
  their text is never stored.
- leads gain research_status (ready, waiting for more coverage, failed), research_note and researched_at.

Revision ID: 0007
Revises: 0006
"""

from __future__ import annotations

from alembic import context, op

from newspilot.config import validate_role_name

revision = "0007"
down_revision = "0006"
branch_labels = None
depends_on = None


def upgrade() -> None:
    app = validate_role_name(context.config.attributes["app_role"])
    op.execute(f"""
    CREATE TABLE research_sources (
        id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
        tenant_id    uuid NOT NULL REFERENCES tenants (id),
        lead_id      uuid NOT NULL,
        url          text NOT NULL,
        url_hash     varchar(64) NOT NULL,
        outlet       varchar(253) NOT NULL,
        outlet_name  text,
        title        text,
        published_at timestamptz,
        role         varchar(16) NOT NULL,
        link_only    boolean NOT NULL DEFAULT false,
        body         text,
        words        integer NOT NULL DEFAULT 0,
        fetched_via  varchar(16) NOT NULL,
        fetched_at   timestamptz NOT NULL DEFAULT now(),
        CONSTRAINT uq_research_sources_lead_url UNIQUE (tenant_id, lead_id, url_hash),
        CONSTRAINT fk_research_sources_lead FOREIGN KEY (tenant_id, lead_id) REFERENCES leads (tenant_id, id),
        CONSTRAINT ck_research_sources_role_valid CHECK (role IN ('original', 'related', 'official')),
        CONSTRAINT ck_research_sources_fetched_via_valid CHECK (fetched_via IN ('direct', 'search', 'none')),
        -- A link-only outlet's text is never stored.
        CONSTRAINT ck_research_sources_link_only_no_text CHECK (NOT link_only OR (body IS NULL AND words = 0))
    );
    CREATE INDEX ix_research_sources_lead ON research_sources (tenant_id, lead_id);

    ALTER TABLE leads
        ADD COLUMN research_status varchar(16),
        ADD COLUMN research_note text,
        ADD COLUMN researched_at timestamptz,
        ADD CONSTRAINT ck_leads_research_status_valid
            CHECK (research_status IS NULL OR research_status IN ('ready', 'waiting', 'failed'));

    ALTER TABLE research_sources ENABLE ROW LEVEL SECURITY;
    ALTER TABLE research_sources FORCE ROW LEVEL SECURITY;
    CREATE POLICY tenant_isolation ON research_sources
        USING (tenant_id = newspilot_current_tenant())
        WITH CHECK (tenant_id = newspilot_current_tenant());
    GRANT SELECT, INSERT, UPDATE, DELETE ON research_sources TO {app};
    """)


def downgrade() -> None:
    op.execute("""
    ALTER TABLE leads DROP CONSTRAINT IF EXISTS ck_leads_research_status_valid,
        DROP COLUMN IF EXISTS researched_at, DROP COLUMN IF EXISTS research_note,
        DROP COLUMN IF EXISTS research_status;
    DROP TABLE IF EXISTS research_sources CASCADE;
    """)

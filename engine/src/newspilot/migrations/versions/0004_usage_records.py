# SPDX-License-Identifier: AGPL-3.0-only
"""usage_records: one row per call to an AI model or other paid provider.

Used to measure cost per article and to compare model variants. Nothing is ever blocked on these records. Rows are
append-only and scoped by tenant with forced row-level security.

article_id and lead_id are plain references, not foreign keys: usage is recorded in its own transaction, often for
a lead or article that the caller has not committed yet, or that is later rolled back. A record for work that never
landed is still a true record of money spent.

Revision ID: 0004
Revises: 0003
"""

from __future__ import annotations

from alembic import context, op

from newspilot.config import validate_role_name

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None


def upgrade() -> None:
    app = validate_role_name(context.config.attributes["app_role"])
    op.execute(f"""
    CREATE TABLE usage_records (
        id                bigserial PRIMARY KEY,
        tenant_id         uuid NOT NULL REFERENCES tenants (id),
        occurred_at       timestamptz NOT NULL DEFAULT clock_timestamp(),
        kind              varchar(16) NOT NULL DEFAULT 'llm',
        stage             varchar(32) NOT NULL,
        provider          varchar(32) NOT NULL,
        model             text NOT NULL,
        variant           text,
        -- Whose key paid: "tenant" (the site's own key) or "platform" (the installation's key).
        key_source        varchar(16) NOT NULL,
        article_id        uuid,
        lead_id           uuid,
        prompt_tokens     integer,
        completion_tokens integer,
        units             integer,
        cost_usd          numeric(14, 6),
        latency_ms        integer,
        ok                boolean NOT NULL,
        error             text,
        request_id        text,
        CONSTRAINT ck_usage_kind_valid CHECK (kind IN ('llm', 'search', 'image', 'other')),
        CONSTRAINT ck_usage_key_source_valid CHECK (key_source IN ('tenant', 'platform')),
        CONSTRAINT ck_usage_counts_non_negative CHECK (coalesce(prompt_tokens, 0) >= 0
            AND coalesce(completion_tokens, 0) >= 0 AND coalesce(units, 0) >= 0 AND coalesce(cost_usd, 0) >= 0)
    );
    CREATE INDEX ix_usage_tenant_article ON usage_records (tenant_id, article_id);
    CREATE INDEX ix_usage_tenant_lead ON usage_records (tenant_id, lead_id);
    CREATE INDEX ix_usage_tenant_time ON usage_records (tenant_id, occurred_at DESC);

    CREATE TRIGGER usage_records_append_only BEFORE UPDATE OR DELETE ON usage_records
        FOR EACH ROW EXECUTE FUNCTION newspilot_append_only();
    CREATE TRIGGER usage_records_no_truncate BEFORE TRUNCATE ON usage_records
        FOR EACH STATEMENT EXECUTE FUNCTION newspilot_append_only();

    ALTER TABLE usage_records ENABLE ROW LEVEL SECURITY;
    ALTER TABLE usage_records FORCE ROW LEVEL SECURITY;
    CREATE POLICY tenant_isolation ON usage_records
        USING (tenant_id = newspilot_current_tenant())
        WITH CHECK (tenant_id = newspilot_current_tenant());

    GRANT SELECT, INSERT ON usage_records TO {app};
    GRANT USAGE ON SEQUENCE usage_records_id_seq TO {app};
    """)


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS usage_records CASCADE;")

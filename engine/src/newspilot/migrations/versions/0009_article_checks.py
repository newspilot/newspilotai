# SPDX-License-Identifier: AGPL-3.0-only
"""article_checks: the result of each quality check, tied to the exact revision it checked.

Append-only, like revisions and approvals. A check of an older revision never applies to newer text: the gate
compares content hashes.

Revision ID: 0009
Revises: 0008
"""

from __future__ import annotations

from alembic import context, op

from newspilot.config import validate_role_name

revision = "0009"
down_revision = "0008"
branch_labels = None
depends_on = None


def upgrade() -> None:
    app = validate_role_name(context.config.attributes["app_role"])
    op.execute(f"""
    CREATE TABLE article_checks (
        id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
        tenant_id        uuid NOT NULL REFERENCES tenants (id),
        article_id       uuid NOT NULL,
        revision_id      uuid NOT NULL,
        content_hash     varchar(64) NOT NULL,
        version          integer NOT NULL,
        quality_passed   boolean NOT NULL,
        gain_passed      boolean NOT NULL,
        credit_passed    boolean NOT NULL,
        score            integer,
        gain             integer,
        restated         double precision,
        words            integer NOT NULL,
        outcome          varchar(16) NOT NULL,
        reason           text,
        findings         jsonb NOT NULL,
        checked_at       timestamptz NOT NULL DEFAULT clock_timestamp(),
        CONSTRAINT fk_article_checks_revision FOREIGN KEY (tenant_id, article_id, revision_id)
            REFERENCES article_revisions (tenant_id, article_id, id),
        CONSTRAINT ck_article_checks_outcome_valid CHECK (outcome IN ('passed', 'held', 'unavailable'))
    );
    CREATE INDEX ix_article_checks_article ON article_checks (tenant_id, article_id, checked_at DESC);
    CREATE TRIGGER article_checks_append_only BEFORE UPDATE OR DELETE ON article_checks
        FOR EACH ROW EXECUTE FUNCTION newspilot_append_only();

    ALTER TABLE article_checks ENABLE ROW LEVEL SECURITY;
    ALTER TABLE article_checks FORCE ROW LEVEL SECURITY;
    CREATE POLICY tenant_isolation ON article_checks
        USING (tenant_id = newspilot_current_tenant())
        WITH CHECK (tenant_id = newspilot_current_tenant());
    GRANT SELECT, INSERT ON article_checks TO {app};
    """)


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS article_checks CASCADE;")

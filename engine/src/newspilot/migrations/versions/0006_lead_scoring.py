# SPDX-License-Identifier: AGPL-3.0-only
"""Lead scoring.

- categories.description: what belongs in a category, in the site owner's words (used to suggest one).
- leads gain score_reason, suggested_category_id, duplicate_of and scored_at.
- New lead status "skipped": the scorer decided the idea is not worth an editor's time (low score, a repeat, or
  over the site's daily number of ideas). "rejected" stays reserved for a person's decision.

Revision ID: 0006
Revises: 0005
"""

from __future__ import annotations

from alembic import context, op

from newspilot.config import validate_role_name

revision = "0006"
down_revision = "0005"
branch_labels = None
depends_on = None


def upgrade() -> None:
    app = validate_role_name(context.config.attributes["app_role"])
    op.execute(f"""
    ALTER TABLE categories ADD COLUMN description text;
    GRANT UPDATE (description) ON categories TO {app};

    ALTER TABLE leads
        ADD COLUMN score_reason text,
        ADD COLUMN suggested_category_id uuid,
        ADD COLUMN duplicate_of uuid,
        ADD COLUMN scored_at timestamptz,
        ADD CONSTRAINT fk_leads_suggested_category FOREIGN KEY (tenant_id, suggested_category_id)
            REFERENCES categories (tenant_id, id) ON DELETE SET NULL (suggested_category_id),
        ADD CONSTRAINT fk_leads_duplicate_of FOREIGN KEY (tenant_id, duplicate_of)
            REFERENCES leads (tenant_id, id) ON DELETE SET NULL (duplicate_of),
        ADD CONSTRAINT ck_leads_score_range CHECK (score IS NULL OR (score >= 0 AND score <= 10)),
        DROP CONSTRAINT ck_leads_status_valid,
        ADD CONSTRAINT ck_leads_status_valid CHECK (status IN
            ('new', 'shortlisted', 'skipped', 'approved', 'drafting', 'drafted', 'rejected', 'expired'));
    CREATE INDEX ix_leads_tenant_status ON leads (tenant_id, status, created_at);
    """)


def downgrade() -> None:
    op.execute("""
    DROP INDEX IF EXISTS ix_leads_tenant_status;
    UPDATE leads SET status = 'rejected' WHERE status = 'skipped';
    ALTER TABLE leads
        DROP CONSTRAINT ck_leads_status_valid,
        ADD CONSTRAINT ck_leads_status_valid CHECK (status IN
            ('new', 'shortlisted', 'approved', 'drafting', 'drafted', 'rejected', 'expired')),
        DROP CONSTRAINT IF EXISTS ck_leads_score_range,
        DROP CONSTRAINT IF EXISTS fk_leads_duplicate_of,
        DROP CONSTRAINT IF EXISTS fk_leads_suggested_category,
        DROP COLUMN IF EXISTS scored_at, DROP COLUMN IF EXISTS duplicate_of,
        DROP COLUMN IF EXISTS suggested_category_id, DROP COLUMN IF EXISTS score_reason;
    ALTER TABLE categories DROP COLUMN IF EXISTS description;
    """)

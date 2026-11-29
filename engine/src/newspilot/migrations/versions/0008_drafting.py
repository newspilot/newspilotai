# SPDX-License-Identifier: AGPL-3.0-only
"""Drafting: one article per lead, and a note on the lead about the last drafting attempt.

The unique index makes drafting idempotent: a retried job can never create a second article for the same story.

Also: leads.created_at now defaults to clock_timestamp() instead of now(), so leads created in one transaction (one
scout run) keep a definite order, which is the feed's order.

Revision ID: 0008
Revises: 0007
"""

from __future__ import annotations

from alembic import op

revision = "0008"
down_revision = "0007"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
    CREATE UNIQUE INDEX uq_articles_tenant_lead ON articles (tenant_id, lead_id) WHERE lead_id IS NOT NULL;
    ALTER TABLE leads ADD COLUMN draft_note text;
    ALTER TABLE leads ALTER COLUMN created_at SET DEFAULT clock_timestamp();
    """)


def downgrade() -> None:
    op.execute("""
    ALTER TABLE leads ALTER COLUMN created_at SET DEFAULT now();
    ALTER TABLE leads DROP COLUMN IF EXISTS draft_note;
    DROP INDEX IF EXISTS uq_articles_tenant_lead;
    """)

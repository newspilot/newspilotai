# SPDX-License-Identifier: AGPL-3.0-only
"""Refreshing an article: an editor pastes the address of a published article, and the engine looks for fresh
reporting and improves it, through the same checks and approval as a follow-up update.

- leads.kind: 'story' (from a feed, the default) or 'refresh' (an editor asked to refresh leads.follow_up_of). A
  refresh is approved by the person who asked for it.
- leads.research_status gains 'nothing_new': a refresh that found no fresh reporting, so the article is left as it
  is.

Revision ID: 0017
Revises: 0016
"""

from __future__ import annotations

from alembic import op

revision = "0017"
down_revision = "0016"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
    ALTER TABLE leads ADD COLUMN kind varchar(16) NOT NULL DEFAULT 'story';
    ALTER TABLE leads ADD CONSTRAINT ck_leads_kind_valid CHECK (kind IN ('story', 'refresh'));
    ALTER TABLE leads ADD CONSTRAINT ck_leads_refresh_has_article CHECK (kind <> 'refresh' OR follow_up_of IS NOT NULL);
    ALTER TABLE leads DROP CONSTRAINT ck_leads_research_status_valid;
    ALTER TABLE leads ADD CONSTRAINT ck_leads_research_status_valid
        CHECK (research_status IS NULL OR research_status IN ('ready', 'waiting', 'failed', 'nothing_new'));
    """)


def downgrade() -> None:
    op.execute("""
    UPDATE leads SET research_status = 'failed' WHERE research_status = 'nothing_new';
    ALTER TABLE leads DROP CONSTRAINT ck_leads_research_status_valid;
    ALTER TABLE leads ADD CONSTRAINT ck_leads_research_status_valid
        CHECK (research_status IS NULL OR research_status IN ('ready', 'waiting', 'failed'));
    ALTER TABLE leads DROP CONSTRAINT IF EXISTS ck_leads_refresh_has_article;
    ALTER TABLE leads DROP CONSTRAINT IF EXISTS ck_leads_kind_valid;
    ALTER TABLE leads DROP COLUMN IF EXISTS kind;
    """)

# SPDX-License-Identifier: AGPL-3.0-only
"""Follow-up stories: a new development updates the article the site already published, instead of a near-copy.

- leads.follow_up_of: the published article a story idea is a new development of (set by scoring).
- article_revisions.origin gains 'update': the engine revising a published article with new reporting. It needs a
  quality check and an approval like any other change.
- article_publications.update_version: the Directus content version holding an update for an editor to review and
  promote (human publishing mode), so the live article never changes before a person approves.

Revision ID: 0016
Revises: 0015
"""

from __future__ import annotations

from alembic import op

revision = "0016"
down_revision = "0015"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
    ALTER TABLE leads ADD COLUMN follow_up_of uuid REFERENCES articles (id);
    ALTER TABLE article_publications ADD COLUMN update_version text;
    ALTER TABLE article_revisions DROP CONSTRAINT ck_revisions_origin_valid;
    ALTER TABLE article_revisions ADD CONSTRAINT ck_revisions_origin_valid CHECK (origin IN
        ('draft', 'humanize', 'quality_fix', 'regenerate', 'human_edit', 'import', 'internal_links', 'update'));
    """)


def downgrade() -> None:
    op.execute("""
    ALTER TABLE article_revisions DROP CONSTRAINT ck_revisions_origin_valid;
    ALTER TABLE article_revisions ADD CONSTRAINT ck_revisions_origin_valid CHECK (origin IN
        ('draft', 'humanize', 'quality_fix', 'regenerate', 'human_edit', 'import', 'internal_links'));
    ALTER TABLE article_publications DROP COLUMN IF EXISTS update_version;
    ALTER TABLE leads DROP COLUMN IF EXISTS follow_up_of;
    """)

# SPDX-License-Identifier: AGPL-3.0-only
"""Publishing to Directus: authors, bylines and the link between an article and its Directus item.

- authors: the site's real authors, mirrored from the Directus "author" collection (external_id is the Directus
  id). One is the default; a category can name its own author, and several categories can share one. is_demo marks
  the placeholder seeded at installation until it is renamed.
- categories.author_id and articles.author_id: who writes for a category, and the byline an article went out with.
- article_publications: the Directus item an article was written to, which revision was sent, and what Directus
  last said about it (draft, published, archived), so the worker can notice an editor publishing or editing there.
- tenant_schedule.last_cms_sync_at: when categories and authors were last read from Directus.

Revision ID: 0012
Revises: 0011
"""

from __future__ import annotations

from alembic import context, op

from newspilot.config import validate_role_name

revision = "0012"
down_revision = "0011"
branch_labels = None
depends_on = None


def upgrade() -> None:
    app = validate_role_name(context.config.attributes["app_role"])
    op.execute(f"""
    CREATE TABLE authors (
        id          uuid PRIMARY KEY DEFAULT gen_random_uuid(),
        tenant_id   uuid NOT NULL REFERENCES tenants (id),
        external_id text NOT NULL,
        name        text NOT NULL,
        slug        text,
        is_default  boolean NOT NULL DEFAULT false,
        is_demo     boolean NOT NULL DEFAULT false,
        active      boolean NOT NULL DEFAULT true,
        created_at  timestamptz NOT NULL DEFAULT now(),
        updated_at  timestamptz NOT NULL DEFAULT now(),
        UNIQUE (tenant_id, external_id)
    );
    CREATE UNIQUE INDEX uq_authors_one_default ON authors (tenant_id) WHERE is_default;
    ALTER TABLE authors ENABLE ROW LEVEL SECURITY;
    ALTER TABLE authors FORCE ROW LEVEL SECURITY;
    CREATE POLICY tenant_isolation ON authors
        USING (tenant_id = newspilot_current_tenant())
        WITH CHECK (tenant_id = newspilot_current_tenant());
    GRANT SELECT, INSERT, UPDATE ON authors TO {app};

    ALTER TABLE categories ADD COLUMN author_id uuid REFERENCES authors (id);
    ALTER TABLE articles ADD COLUMN author_id uuid REFERENCES authors (id);
    GRANT UPDATE (author_id) ON categories, articles TO {app};

    CREATE TABLE article_publications (
        article_id         uuid PRIMARY KEY REFERENCES articles (id),
        tenant_id          uuid NOT NULL REFERENCES tenants (id),
        target             varchar(16) NOT NULL CHECK (target IN ('directus')),
        external_id        text NOT NULL,
        slug               text NOT NULL,
        sent_revision_id   uuid NOT NULL,
        remote_status      varchar(16) NOT NULL,
        remote_updated_at  text,
        last_error         text,
        created_at         timestamptz NOT NULL DEFAULT now(),
        synced_at          timestamptz NOT NULL DEFAULT now(),
        UNIQUE (tenant_id, target, external_id)
    );
    ALTER TABLE article_publications ENABLE ROW LEVEL SECURITY;
    ALTER TABLE article_publications FORCE ROW LEVEL SECURITY;
    CREATE POLICY tenant_isolation ON article_publications
        USING (tenant_id = newspilot_current_tenant())
        WITH CHECK (tenant_id = newspilot_current_tenant());
    GRANT SELECT, INSERT, UPDATE ON article_publications TO {app};

    ALTER TABLE tenant_schedule ADD COLUMN last_cms_sync_at timestamptz;
    """)


def downgrade() -> None:
    op.execute("""
    ALTER TABLE tenant_schedule DROP COLUMN IF EXISTS last_cms_sync_at;
    DROP TABLE IF EXISTS article_publications CASCADE;
    ALTER TABLE articles DROP COLUMN IF EXISTS author_id;
    ALTER TABLE categories DROP COLUMN IF EXISTS author_id;
    DROP TABLE IF EXISTS authors CASCADE;
    """)

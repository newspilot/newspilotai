# SPDX-License-Identifier: AGPL-3.0-only
"""The read-only articles API (newspilot.api): API keys, and the changes feed.

- api_keys: a site's keys. Only a SHA-256 hash of each key is kept, with its first characters so people can tell
  keys apart. A key reads the site's published articles, nothing else. Revoking keeps the row (revoked_at).
- article_feed: each article's last published state as a fingerprint, with the number of its latest change from
  article_feed_seq, so /api/v1/changes can say what was published, updated or taken down since a cursor.

Revision ID: 0019
Revises: 0018
"""

from __future__ import annotations

from alembic import context, op

from newspilot.config import validate_role_name

revision = "0019"
down_revision = "0018"
branch_labels = None
depends_on = None

TABLES = ("api_keys", "article_feed")


def upgrade() -> None:
    app = validate_role_name(context.config.attributes["app_role"])
    op.execute("""
    CREATE TABLE api_keys (
        id            uuid PRIMARY KEY DEFAULT gen_random_uuid(),
        tenant_id     uuid NOT NULL REFERENCES tenants (id),
        name          text NOT NULL CHECK (length(name) BETWEEN 1 AND 80),
        prefix        varchar(16) NOT NULL,
        hash          char(64) NOT NULL UNIQUE,
        created_by    text NOT NULL,
        created_at    timestamptz NOT NULL DEFAULT now(),
        last_used_at  timestamptz,
        revoked_at    timestamptz
    );
    CREATE INDEX api_keys_tenant ON api_keys (tenant_id);
    CREATE SEQUENCE article_feed_seq;
    CREATE TABLE article_feed (
        article_id   uuid PRIMARY KEY REFERENCES articles (id),
        tenant_id    uuid NOT NULL REFERENCES tenants (id),
        fingerprint  text NOT NULL,
        live         boolean NOT NULL,
        kind         varchar(24) NOT NULL
                         CHECK (kind IN ('article.published', 'article.updated', 'article.unpublished')),
        seq          bigint NOT NULL,
        changed_at   timestamptz NOT NULL DEFAULT now()
    );
    CREATE INDEX article_feed_tenant_seq ON article_feed (tenant_id, seq);
    """)
    for table in TABLES:
        op.execute(f"""
        ALTER TABLE {table} ENABLE ROW LEVEL SECURITY;
        ALTER TABLE {table} FORCE ROW LEVEL SECURITY;
        CREATE POLICY tenant_isolation ON {table}
            USING (tenant_id = newspilot_current_tenant())
            WITH CHECK (tenant_id = newspilot_current_tenant());
        """)
    op.execute(f"""
    GRANT SELECT, INSERT, UPDATE ON api_keys TO {app};
    GRANT SELECT, INSERT, UPDATE ON article_feed TO {app};
    GRANT USAGE ON SEQUENCE article_feed_seq TO {app};
    """)


def downgrade() -> None:
    for table in reversed(TABLES):
        op.execute(f"DROP TABLE IF EXISTS {table}")
    op.execute("DROP SEQUENCE IF EXISTS article_feed_seq")

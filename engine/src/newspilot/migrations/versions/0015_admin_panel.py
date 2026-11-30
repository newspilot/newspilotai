# SPDX-License-Identifier: AGPL-3.0-only
"""The admin panel's people and sessions, and internal links as a kind of revision.

- panel_users: the people who can sign in to a site's admin panel, each with their own email and password (stored
  as a scrypt hash, never the password). role is admin (everything) or editor (no keys, models or people).
  Emails are unique per site.
- panel_sessions: signed-in browsers. Only a hash of the session token is stored, so a copy of the database cannot be
  used to sign in. Sessions expire, and signing out ends them.
- article_revisions.origin gains 'internal_links': the engine adding links to the site's own articles is recorded
  as its own revision, like every other change to an article's text.

Revision ID: 0015
Revises: 0014
"""

from __future__ import annotations

from alembic import context, op

from newspilot.config import validate_role_name

revision = "0015"
down_revision = "0014"
branch_labels = None
depends_on = None


def upgrade() -> None:
    app = validate_role_name(context.config.attributes["app_role"])
    op.execute("""
    CREATE TABLE panel_users (
        id             uuid PRIMARY KEY DEFAULT gen_random_uuid(),
        tenant_id      uuid NOT NULL REFERENCES tenants (id),
        email          text NOT NULL CHECK (email = lower(email) AND email ~ '^[^@\\s]+@[^@\\s]+\\.[^@\\s]+$'),
        name           text NOT NULL,
        password_hash  text NOT NULL,
        role           varchar(8) NOT NULL CHECK (role IN ('admin', 'editor')),
        active         boolean NOT NULL DEFAULT true,
        last_login_at  timestamptz,
        created_at     timestamptz NOT NULL DEFAULT now(),
        updated_at     timestamptz NOT NULL DEFAULT now(),
        UNIQUE (tenant_id, email)
    );
    CREATE TABLE panel_sessions (
        token_hash  varchar(64) PRIMARY KEY,
        tenant_id   uuid NOT NULL REFERENCES tenants (id),
        user_id     uuid NOT NULL REFERENCES panel_users (id),
        csrf        varchar(64) NOT NULL,
        expires_at  timestamptz NOT NULL,
        created_at  timestamptz NOT NULL DEFAULT now()
    );
    """)
    for table in ("panel_users", "panel_sessions"):
        op.execute(f"""
        ALTER TABLE {table} ENABLE ROW LEVEL SECURITY;
        ALTER TABLE {table} FORCE ROW LEVEL SECURITY;
        CREATE POLICY tenant_isolation ON {table}
            USING (tenant_id = newspilot_current_tenant())
            WITH CHECK (tenant_id = newspilot_current_tenant());
        """)
    op.execute(f"""
    GRANT SELECT, INSERT, UPDATE ON panel_users TO {app};
    GRANT SELECT, INSERT, DELETE ON panel_sessions TO {app};

    ALTER TABLE article_revisions DROP CONSTRAINT ck_revisions_origin_valid;
    ALTER TABLE article_revisions ADD CONSTRAINT ck_revisions_origin_valid CHECK (origin IN
        ('draft', 'humanize', 'quality_fix', 'regenerate', 'human_edit', 'import', 'internal_links'));
    """)


def downgrade() -> None:
    op.execute("""
    ALTER TABLE article_revisions DROP CONSTRAINT ck_revisions_origin_valid;
    ALTER TABLE article_revisions ADD CONSTRAINT ck_revisions_origin_valid CHECK (origin IN
        ('draft', 'humanize', 'quality_fix', 'regenerate', 'human_edit', 'import'));
    DROP TABLE IF EXISTS panel_sessions CASCADE;
    DROP TABLE IF EXISTS panel_users CASCADE;
    """)

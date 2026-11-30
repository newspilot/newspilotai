# SPDX-License-Identifier: AGPL-3.0-only
"""The newsletter: a daily or weekly digest of the site's published articles, by email (newspilot.newsletter).

- newsletter_subscribers: readers who signed up on the website. "pending" until they confirm from the email they
  were sent (double opt-in); "unsubscribed" when they leave. Only the address and those times are kept.
- newsletter_issues: one row per digest period (a day or a week in the site's time zone), so each is sent once:
  sent, skipped (by an editor, or with no new articles) or failed.
- newsletter_deliveries: who an issue was sent to, so an interrupted send carries on without sending twice.

Revision ID: 0018
Revises: 0017
"""

from __future__ import annotations

from alembic import context, op

from newspilot.config import validate_role_name

revision = "0018"
down_revision = "0017"
branch_labels = None
depends_on = None

TABLES = ("newsletter_subscribers", "newsletter_issues", "newsletter_deliveries")


def upgrade() -> None:
    app = validate_role_name(context.config.attributes["app_role"])
    op.execute("""
    CREATE TABLE newsletter_subscribers (
        id                 uuid PRIMARY KEY DEFAULT gen_random_uuid(),
        tenant_id          uuid NOT NULL REFERENCES tenants (id),
        email              text NOT NULL CHECK (email = lower(email) AND email ~ '^[^@\\s]+@[^@\\s]+\\.[^@\\s]+$'
                                                AND length(email) <= 254),
        status             varchar(16) NOT NULL DEFAULT 'pending'
                               CHECK (status IN ('pending', 'confirmed', 'unsubscribed')),
        confirm_sent_at    timestamptz,
        confirmed_at       timestamptz,
        unsubscribed_at    timestamptz,
        created_at         timestamptz NOT NULL DEFAULT now(),
        updated_at         timestamptz NOT NULL DEFAULT now(),
        UNIQUE (tenant_id, email),
        CONSTRAINT ck_confirmed_has_time CHECK (status <> 'confirmed' OR confirmed_at IS NOT NULL)
    );
    CREATE TABLE newsletter_issues (
        id            uuid PRIMARY KEY DEFAULT gen_random_uuid(),
        tenant_id     uuid NOT NULL REFERENCES tenants (id),
        period        varchar(16) NOT NULL,
        status        varchar(16) NOT NULL CHECK (status IN ('sending', 'sent', 'skipped', 'failed')),
        subject       text,
        articles      jsonb NOT NULL DEFAULT '[]',
        sent_count    integer NOT NULL DEFAULT 0,
        note          text,
        decided_by    text,
        created_at    timestamptz NOT NULL DEFAULT now(),
        finished_at   timestamptz,
        UNIQUE (tenant_id, period)
    );
    CREATE TABLE newsletter_deliveries (
        issue_id       uuid NOT NULL REFERENCES newsletter_issues (id),
        subscriber_id  uuid NOT NULL REFERENCES newsletter_subscribers (id),
        tenant_id      uuid NOT NULL REFERENCES tenants (id),
        sent_at        timestamptz NOT NULL DEFAULT now(),
        PRIMARY KEY (issue_id, subscriber_id)
    );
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
    GRANT SELECT, INSERT, UPDATE, DELETE ON newsletter_subscribers TO {app};
    GRANT SELECT, INSERT, UPDATE ON newsletter_issues TO {app};
    GRANT SELECT, INSERT, DELETE ON newsletter_deliveries TO {app};
    """)


def downgrade() -> None:
    for table in reversed(TABLES):
        op.execute(f"DROP TABLE IF EXISTS {table}")

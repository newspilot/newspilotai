# SPDX-License-Identifier: AGPL-3.0-only
"""Slack approvals: which story ideas were posted where, and the Urgent flag.

- lead_notices: one row per story idea per notification channel ("slack" for now), with the message's reference
  (the Slack channel and timestamp), so an idea is posted once and its message can be removed after a decision.
- leads.urgent: an editor approved the idea with "Urgent". The worker researches and drafts urgent ideas first.

Revision ID: 0011
Revises: 0010
"""

from __future__ import annotations

from alembic import context, op

from newspilot.config import validate_role_name

revision = "0011"
down_revision = "0010"
branch_labels = None
depends_on = None


def upgrade() -> None:
    app = validate_role_name(context.config.attributes["app_role"])
    op.execute(f"""
    CREATE TABLE lead_notices (
        id          uuid PRIMARY KEY DEFAULT gen_random_uuid(),
        tenant_id   uuid NOT NULL REFERENCES tenants (id),
        lead_id     uuid NOT NULL REFERENCES leads (id),
        via         varchar(16) NOT NULL CHECK (via IN ('slack')),
        channel     text NOT NULL,
        message_ref text NOT NULL,
        posted_at   timestamptz NOT NULL DEFAULT now(),
        cleared_at  timestamptz,
        UNIQUE (tenant_id, lead_id, via)
    );
    ALTER TABLE lead_notices ENABLE ROW LEVEL SECURITY;
    ALTER TABLE lead_notices FORCE ROW LEVEL SECURITY;
    CREATE POLICY tenant_isolation ON lead_notices
        USING (tenant_id = newspilot_current_tenant())
        WITH CHECK (tenant_id = newspilot_current_tenant());
    GRANT SELECT, INSERT, UPDATE ON lead_notices TO {app};

    ALTER TABLE leads ADD COLUMN urgent boolean NOT NULL DEFAULT false;
    """)


def downgrade() -> None:
    op.execute("""
    ALTER TABLE leads DROP COLUMN IF EXISTS urgent;
    DROP TABLE IF EXISTS lead_notices CASCADE;
    """)

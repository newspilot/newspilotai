# SPDX-License-Identifier: AGPL-3.0-only
"""The worker: a per-site schedule with a lease, and retry bookkeeping on leads.

- tenant_schedule: one row per site. A worker claims a site by taking its lease (locked_by, lease_until) and gives
  it back when done. A lease that runs out, because a worker crashed, can be taken by another worker. It also
  records when the site was last scouted.
- leads gain attempts and next_attempt_at: research and drafting share one retry counter, as in the earlier bots,
  so a lead is never tried more than a few times in all.

Revision ID: 0010
Revises: 0009
"""

from __future__ import annotations

from alembic import context, op

from newspilot.config import validate_role_name

revision = "0010"
down_revision = "0009"
branch_labels = None
depends_on = None


def upgrade() -> None:
    app = validate_role_name(context.config.attributes["app_role"])
    op.execute(f"""
    CREATE TABLE tenant_schedule (
        tenant_id      uuid PRIMARY KEY REFERENCES tenants (id),
        locked_by      text,
        lease_until    timestamptz,
        last_scout_at  timestamptz,
        last_score_at  timestamptz,
        last_run_at    timestamptz,
        last_run_note  text
    );
    ALTER TABLE tenant_schedule ENABLE ROW LEVEL SECURITY;
    ALTER TABLE tenant_schedule FORCE ROW LEVEL SECURITY;
    CREATE POLICY tenant_isolation ON tenant_schedule
        USING (tenant_id = newspilot_current_tenant())
        WITH CHECK (tenant_id = newspilot_current_tenant());
    GRANT SELECT, INSERT, UPDATE ON tenant_schedule TO {app};

    ALTER TABLE leads
        ADD COLUMN attempts integer NOT NULL DEFAULT 0,
        ADD COLUMN next_attempt_at timestamptz;
    """)


def downgrade() -> None:
    op.execute("""
    ALTER TABLE leads DROP COLUMN IF EXISTS next_attempt_at, DROP COLUMN IF EXISTS attempts;
    DROP TABLE IF EXISTS tenant_schedule CASCADE;
    """)

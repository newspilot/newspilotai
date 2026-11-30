# SPDX-License-Identifier: AGPL-3.0-only
"""Licensed images, with stored provenance.

- article_images: every image chosen for an article, with where it came from (Wikimedia Commons, Openverse, an
  openly licensed reference article, a press outlet the site marked, or an AI illustration), its licence and
  licence address, its creator and the credit shown to readers, its size and checksum, the vision check's result and
  the Directus file it became. Rows are never rewritten: a better image later becomes a new row, and the old one is
  marked replaced.
- article_image_state: one row per article, for the image step and the backfill: what the article has now (a
  photo, an AI illustration, nothing, or an image an editor chose), how many searches ran and when the next is due.
- outlet_rules.press_images: the site owner says this outlet's own images may be used (a company's or a public
  body's newsroom). It is recorded as the owner's decision, not as a machine-checked licence.

Revision ID: 0014
Revises: 0013
"""

from __future__ import annotations

from alembic import context, op

from newspilot.config import validate_role_name

revision = "0014"
down_revision = "0013"
branch_labels = None
depends_on = None


def upgrade() -> None:
    app = validate_role_name(context.config.attributes["app_role"])
    op.execute(f"""
    CREATE TABLE article_images (
        id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
        tenant_id        uuid NOT NULL REFERENCES tenants (id),
        article_id       uuid NOT NULL REFERENCES articles (id),
        origin           varchar(16) NOT NULL CHECK (origin IN ('wikimedia', 'openverse', 'reference', 'press', 'ai')),
        page_url         text,
        file_url         text,
        title            text,
        creator          text,
        licence          text NOT NULL,
        licence_url      text,
        credit           text NOT NULL,
        alt              text,
        width            integer,
        height           integer,
        sha256           varchar(64) NOT NULL,
        ai_generated     boolean NOT NULL DEFAULT false,
        check_result     varchar(16) NOT NULL CHECK (check_result IN ('passed', 'unavailable', 'skipped')),
        check_note       text,
        directus_file_id text,
        status           varchar(16) NOT NULL DEFAULT 'current' CHECK (status IN ('current', 'replaced')),
        created_at       timestamptz NOT NULL DEFAULT now(),
        CONSTRAINT ck_article_images_ai_labelled CHECK (ai_generated = (origin = 'ai'))
    );
    CREATE UNIQUE INDEX uq_article_images_one_current ON article_images (article_id) WHERE status = 'current';
    ALTER TABLE article_images ENABLE ROW LEVEL SECURITY;
    ALTER TABLE article_images FORCE ROW LEVEL SECURITY;
    CREATE POLICY tenant_isolation ON article_images
        USING (tenant_id = newspilot_current_tenant())
        WITH CHECK (tenant_id = newspilot_current_tenant());
    GRANT SELECT, INSERT ON article_images TO {app};
    GRANT UPDATE (status, directus_file_id) ON article_images TO {app};

    CREATE TABLE article_image_state (
        article_id  uuid PRIMARY KEY REFERENCES articles (id),
        tenant_id   uuid NOT NULL REFERENCES tenants (id),
        has         varchar(8) NOT NULL CHECK (has IN ('photo', 'ai', 'none', 'editor')),
        searches    integer NOT NULL DEFAULT 0,
        next_at     timestamptz,
        note        text,
        created_at  timestamptz NOT NULL DEFAULT now(),
        updated_at  timestamptz NOT NULL DEFAULT now()
    );
    ALTER TABLE article_image_state ENABLE ROW LEVEL SECURITY;
    ALTER TABLE article_image_state FORCE ROW LEVEL SECURITY;
    CREATE POLICY tenant_isolation ON article_image_state
        USING (tenant_id = newspilot_current_tenant())
        WITH CHECK (tenant_id = newspilot_current_tenant());
    GRANT SELECT, INSERT, UPDATE ON article_image_state TO {app};

    ALTER TABLE outlet_rules ADD COLUMN press_images boolean NOT NULL DEFAULT false;
    """)


def downgrade() -> None:
    op.execute("""
    ALTER TABLE outlet_rules DROP COLUMN IF EXISTS press_images;
    DROP TABLE IF EXISTS article_image_state CASCADE;
    DROP TABLE IF EXISTS article_images CASCADE;
    """)

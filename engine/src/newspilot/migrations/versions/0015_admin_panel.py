# SPDX-License-Identifier: AGPL-3.0-only
"""The admin panel's people and sessions, and internal links as a kind of revision.

- panel_users: the people who can sign in to a site's admin panel, each with their own email and password (stored
  as a scrypt hash, never the password). role is admin (everything) or editor (no keys, models or people).
  Emails are unique per site.
- panel_sessions: signed-in browsers. Only a hash of the session token is stored, so a copy of the database cannot be
  used to sign in. Sessions expire, and signing out ends them.
- article_revisions.origin gains 'internal_links': the engine adding links to the site's own articles is recorded
  as its own revision, like every other change to an article's text.
- article_links records every internal link the engine added (forward links in a new article, and backlinks from
  older ones); article_link_state records which articles were linked.
- approvals gain the decision 'links_added': the one change the engine may make to a live article without a new
  review. It carries the previous approval forward to a new revision, and the database refuses it unless the
  title, standfirst and words are exactly the same apart from link tags (newspilot_text_without_links). A carried
  person's approval keeps the article "reviewed by a person"; nothing else changes.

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

    # Internal links, and the one change the engine may make to a live article without a new review: adding or
    # removing links to the site's own articles, with the words otherwise exactly the same.
    op.execute("""
    CREATE TABLE article_links (
        id             uuid PRIMARY KEY DEFAULT gen_random_uuid(),
        tenant_id      uuid NOT NULL REFERENCES tenants (id),
        from_article   uuid NOT NULL REFERENCES articles (id),
        to_article     uuid NOT NULL REFERENCES articles (id),
        anchor         text NOT NULL,
        kind           varchar(8) NOT NULL CHECK (kind IN ('forward', 'backlink')),
        revision_id    uuid NOT NULL,
        created_at     timestamptz NOT NULL DEFAULT now(),
        UNIQUE (tenant_id, from_article, to_article)
    );
    CREATE TABLE article_link_state (
        article_id           uuid PRIMARY KEY REFERENCES articles (id),
        tenant_id            uuid NOT NULL REFERENCES tenants (id),
        forward_at           timestamptz,
        backlinks_at         timestamptz
    );
    """)
    for table in ("article_links", "article_link_state"):
        op.execute(f"""
        ALTER TABLE {table} ENABLE ROW LEVEL SECURITY;
        ALTER TABLE {table} FORCE ROW LEVEL SECURITY;
        CREATE POLICY tenant_isolation ON {table}
            USING (tenant_id = newspilot_current_tenant())
            WITH CHECK (tenant_id = newspilot_current_tenant());
        """)
    op.execute(f"""
    GRANT SELECT, INSERT ON article_links TO {app};
    GRANT SELECT, INSERT, UPDATE ON article_link_state TO {app};

    -- The text without its link tags: two revisions with the same words, but different links, have the same value.
    CREATE FUNCTION newspilot_text_without_links(p text) RETURNS text
        LANGUAGE sql IMMUTABLE
        AS $$ SELECT regexp_replace(coalesce(p, ''), '</?a(\\s[^>]*)?>', '', 'gi') $$;
    GRANT EXECUTE ON FUNCTION newspilot_text_without_links(text) TO {app};

    -- IndexNow: when search engines were last told about changed articles.
    ALTER TABLE tenant_schedule ADD COLUMN last_indexnow_at timestamptz;

    ALTER TABLE approvals ADD COLUMN carried_from uuid REFERENCES approvals (id);
    ALTER TABLE approvals ADD COLUMN carries varchar(20);
    ALTER TABLE approvals DROP CONSTRAINT ck_approvals_decision_valid;
    ALTER TABLE approvals ADD CONSTRAINT ck_approvals_decision_valid
        CHECK (decision IN ('approved', 'auto_approved', 'rejected', 'changes_requested', 'links_added'));
    ALTER TABLE approvals ADD CONSTRAINT ck_approvals_links_added CHECK (
        decision <> 'links_added'
        OR (approver ~ '^system:.+' AND carried_from IS NOT NULL AND carries IN ('approved', 'auto_approved')));

    -- A "links added" decision carries an earlier approval forward to a new revision, and only if: the earlier
    -- approval is the latest decision on the article's previous revision, it is what is carried, and the new text is
    -- word for word the same apart from link tags.
    CREATE OR REPLACE FUNCTION newspilot_approval_guard() RETURNS trigger LANGUAGE plpgsql AS $$
    DECLARE
        prev record;
    BEGIN
        IF NOT EXISTS (SELECT 1 FROM article_revisions r
                       WHERE r.tenant_id = NEW.tenant_id AND r.id = NEW.revision_id
                         AND r.content_hash = NEW.content_hash) THEN
            RAISE EXCEPTION 'approval content_hash does not match revision %', NEW.revision_id;
        END IF;
        IF NEW.decision = 'auto_approved' AND NOT newspilot_auto_path_allowed(NEW.tenant_id, NEW.article_id) THEN
            RAISE EXCEPTION 'auto approval refused: the article is not in auto mode or its lead has no human approval';
        END IF;
        IF NEW.decision = 'links_added' THEN
            SELECT a.decision, a.revision_id, a.carries INTO prev FROM approvals a
            WHERE a.tenant_id = NEW.tenant_id AND a.id = NEW.carried_from AND a.article_id = NEW.article_id;
            IF prev IS NULL
               OR coalesce(prev.carries, prev.decision) IS DISTINCT FROM NEW.carries
               OR (SELECT a.id FROM approvals a WHERE a.tenant_id = NEW.tenant_id AND a.revision_id = prev.revision_id
                   ORDER BY a.decided_at DESC LIMIT 1) IS DISTINCT FROM NEW.carried_from
               OR NOT EXISTS (
                   SELECT 1 FROM article_revisions old_r, article_revisions new_r
                   WHERE old_r.tenant_id = NEW.tenant_id AND old_r.id = prev.revision_id
                     AND new_r.tenant_id = NEW.tenant_id AND new_r.id = NEW.revision_id
                     AND new_r.number = old_r.number + 1
                     AND new_r.title = old_r.title
                     AND new_r.standfirst IS NOT DISTINCT FROM old_r.standfirst
                     AND newspilot_text_without_links(new_r.body_html) = newspilot_text_without_links(old_r.body_html))
            THEN
                RAISE EXCEPTION 'links_added refused: only links may change, from the latest approved revision';
            END IF;
        END IF;
        RETURN NEW;
    END $$;

    -- Publishing: a "links added" decision counts as the decision it carries.
    CREATE OR REPLACE FUNCTION newspilot_publish_guard() RETURNS trigger LANGUAGE plpgsql AS $$
    DECLARE
        decided text;
    BEGIN
        IF NEW.status = 'published' AND (TG_OP = 'INSERT' OR OLD.status IS DISTINCT FROM 'published'
                OR NEW.published_revision_id IS DISTINCT FROM OLD.published_revision_id
                OR NEW.disclosure IS DISTINCT FROM OLD.disclosure) THEN
            SELECT CASE WHEN a.decision = 'links_added' THEN a.carries ELSE a.decision END
            INTO decided
            FROM approvals a JOIN article_revisions r ON r.tenant_id = a.tenant_id AND r.id = a.revision_id
            WHERE a.tenant_id = NEW.tenant_id AND a.revision_id = NEW.published_revision_id
              AND a.content_hash = r.content_hash
            ORDER BY a.decided_at DESC
            LIMIT 1;
            IF decided = 'approved' THEN
                RETURN NEW;
            END IF;
            IF decided = 'auto_approved' AND NEW.disclosure = 'not_human_reviewed'
               AND newspilot_auto_path_allowed(NEW.tenant_id, NEW.id) THEN
                RETURN NEW;
            END IF;
            RAISE EXCEPTION 'revision % has no valid approval for publishing with disclosure %',
                NEW.published_revision_id, NEW.disclosure;
        END IF;
        RETURN NEW;
    END $$;
    """)


def downgrade() -> None:
    # The approval guards go back to their 0002 form only with a full downgrade past 0002; links_added rows block it.
    op.execute("""
    CREATE OR REPLACE FUNCTION newspilot_approval_guard() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
        IF NOT EXISTS (SELECT 1 FROM article_revisions r
                       WHERE r.tenant_id = NEW.tenant_id AND r.id = NEW.revision_id
                         AND r.content_hash = NEW.content_hash) THEN
            RAISE EXCEPTION 'approval content_hash does not match revision %', NEW.revision_id;
        END IF;
        IF NEW.decision = 'auto_approved' AND NOT newspilot_auto_path_allowed(NEW.tenant_id, NEW.article_id) THEN
            RAISE EXCEPTION 'auto approval refused: the article is not in auto mode or its lead has no human approval';
        END IF;
        RETURN NEW;
    END $$;

    CREATE OR REPLACE FUNCTION newspilot_publish_guard() RETURNS trigger LANGUAGE plpgsql AS $$
    DECLARE
        human_ok boolean;
        auto_ok boolean;
    BEGIN
        IF NEW.status = 'published' AND (TG_OP = 'INSERT' OR OLD.status IS DISTINCT FROM 'published'
                OR NEW.published_revision_id IS DISTINCT FROM OLD.published_revision_id
                OR NEW.disclosure IS DISTINCT FROM OLD.disclosure) THEN
            -- The latest decision on this exact text counts: a rejection after an approval revokes it.
            SELECT a.decision = 'approved', a.decision = 'auto_approved'
            INTO human_ok, auto_ok
            FROM approvals a JOIN article_revisions r ON r.tenant_id = a.tenant_id AND r.id = a.revision_id
            WHERE a.tenant_id = NEW.tenant_id AND a.revision_id = NEW.published_revision_id
              AND a.content_hash = r.content_hash
            ORDER BY a.decided_at DESC
            LIMIT 1;
            IF coalesce(human_ok, false) THEN
                RETURN NEW;
            END IF;
            IF coalesce(auto_ok, false) AND NEW.disclosure = 'not_human_reviewed'
               AND newspilot_auto_path_allowed(NEW.tenant_id, NEW.id) THEN
                RETURN NEW;
            END IF;
            RAISE EXCEPTION 'revision % has no valid approval for publishing with disclosure %',
                NEW.published_revision_id, NEW.disclosure;
        END IF;
        RETURN NEW;
    END $$;
    ALTER TABLE approvals DROP CONSTRAINT IF EXISTS ck_approvals_links_added;
    ALTER TABLE approvals DROP CONSTRAINT ck_approvals_decision_valid;
    ALTER TABLE approvals ADD CONSTRAINT ck_approvals_decision_valid
        CHECK (decision IN ('approved', 'auto_approved', 'rejected', 'changes_requested'));
    ALTER TABLE approvals DROP COLUMN IF EXISTS carries;
    ALTER TABLE approvals DROP COLUMN IF EXISTS carried_from;
    DROP FUNCTION IF EXISTS newspilot_text_without_links(text);
    ALTER TABLE tenant_schedule DROP COLUMN IF EXISTS last_indexnow_at;
    DROP TABLE IF EXISTS article_link_state CASCADE;
    DROP TABLE IF EXISTS article_links CASCADE;
    ALTER TABLE article_revisions DROP CONSTRAINT ck_revisions_origin_valid;
    ALTER TABLE article_revisions ADD CONSTRAINT ck_revisions_origin_valid CHECK (origin IN
        ('draft', 'humanize', 'quality_fix', 'regenerate', 'human_edit', 'import'));
    DROP TABLE IF EXISTS panel_sessions CASCADE;
    DROP TABLE IF EXISTS panel_users CASCADE;
    """)

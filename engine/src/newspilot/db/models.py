# SPDX-License-Identifier: AGPL-3.0-only
"""Tenancy-core tables. The schema itself is created by the Alembic migrations, which also add row-level
security, grants and the SQL functions. These models only map the tables for the application.

Rule: every table that holds tenant data has a non-null tenant_id and a forced row-level security policy.
tests/test_tenancy.py fails if a table does not.
"""

from __future__ import annotations

import datetime as dt
import uuid
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    Computed,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Integer,
    LargeBinary,
    MetaData,
    Numeric,
    String,
    Text,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

NAMING = {
    "ix": "ix_%(column_0_label)s",
    "uq": "uq_%(table_name)s_%(column_0_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}


class Base(DeclarativeBase):
    metadata = MetaData(naming_convention=NAMING)


def _now() -> Mapped[dt.datetime]:
    return mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class Tenant(Base):
    """One publication. The open-source edition runs with exactly one."""

    __tablename__ = "tenants"
    __table_args__ = (
        CheckConstraint(r"slug ~ '^[a-z0-9][a-z0-9-]{1,62}$'", name="slug_format"),
        CheckConstraint("status IN ('active', 'paused', 'closed')", name="status_valid"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid())
    slug: Mapped[str] = mapped_column(String(63), nullable=False, unique=True)
    name: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, server_default="active")
    # The publisher that takes editorial responsibility (shown on articles and the AI-use policy page).
    publisher_name: Mapped[str | None] = mapped_column(Text)
    publisher_contact: Mapped[str | None] = mapped_column(Text)
    # The built-in website's host name (migration 0013), for example news.example.com.
    domain: Mapped[str | None] = mapped_column(Text, unique=True)
    # "human" (default): a person approves every final text. "auto": see workflow.auto_approve. Set in migration 0002.
    publish_mode: Mapped[str] = mapped_column(String(8), nullable=False, server_default="human")
    publish_mode_set_by: Mapped[str | None] = mapped_column(Text)
    publish_mode_set_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[dt.datetime] = _now()
    updated_at: Mapped[dt.datetime] = _now()


class TenantSetting(Base):
    """Non-secret configuration, one JSON value per key. Secrets go to TenantSecret, never here."""

    __tablename__ = "tenant_settings"
    __table_args__ = (CheckConstraint(r"key ~ '^[a-z][a-z0-9_.]{0,99}$'", name="key_format"),)

    tenant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("tenants.id", ondelete="CASCADE"), primary_key=True
    )
    key: Mapped[str] = mapped_column(String(100), primary_key=True)
    value: Mapped[Any] = mapped_column(JSONB, nullable=False)
    updated_by: Mapped[str] = mapped_column(Text, nullable=False)
    updated_at: Mapped[dt.datetime] = _now()


class TenantKey(Base):
    """A tenant's data key, encrypted ("wrapped") by the master key. Versioned so keys can be rotated."""

    __tablename__ = "tenant_keys"

    tenant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("tenants.id", ondelete="CASCADE"), primary_key=True
    )
    version: Mapped[int] = mapped_column(Integer, primary_key=True)
    kek_id: Mapped[str] = mapped_column(String(100), nullable=False)
    wrapped_key: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    created_at: Mapped[dt.datetime] = _now()
    retired_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))


class TenantSecret(Base):
    """An API key, CMS credential or token, encrypted with the tenant's data key. Never stored in plain text."""

    __tablename__ = "tenant_secrets"
    __table_args__ = (
        CheckConstraint(r"name ~ '^[a-z][a-z0-9_.]{0,99}$'", name="name_format"),
        CheckConstraint("status IN ('unchecked', 'valid', 'invalid')", name="status_valid"),
        ForeignKeyConstraint(
            ["tenant_id", "key_version"], ["tenant_keys.tenant_id", "tenant_keys.version"], name="fk_secret_key"
        ),
    )

    tenant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("tenants.id", ondelete="CASCADE"), primary_key=True
    )
    name: Mapped[str] = mapped_column(String(100), primary_key=True)
    key_version: Mapped[int] = mapped_column(Integer, nullable=False)
    nonce: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    ciphertext: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    # A keyed hash of the value: shows whether a re-entered value is the same, without revealing it.
    fingerprint: Mapped[str] = mapped_column(String(16), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, server_default="unchecked")
    checked_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    check_message: Mapped[str | None] = mapped_column(Text)
    updated_by: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[dt.datetime] = _now()
    updated_at: Mapped[dt.datetime] = _now()


class AuditEntry(Base):
    """Append-only record of who did what. The database refuses UPDATE and DELETE on this table."""

    __tablename__ = "audit_log"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    tenant_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("tenants.id"), nullable=False)
    occurred_at: Mapped[dt.datetime] = _now()
    actor: Mapped[str] = mapped_column(Text, nullable=False)
    action: Mapped[str] = mapped_column(String(100), nullable=False)
    target_type: Mapped[str | None] = mapped_column(String(100))
    target_id: Mapped[str | None] = mapped_column(Text)
    details: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, server_default="{}")


# ── Content and approval (migration 0002) ─────────────────────────────────────────────────────────────────────────
#
# A lead is a story found in a source. An article goes through revisions; each revision is immutable. An approval
# is a person's sign-off on one exact revision (by content hash). The database refuses to publish a revision that
# has no matching human approval, whatever the application code does.

LEAD_STATUSES = ("new", "shortlisted", "skipped", "approved", "drafting", "drafted", "rejected", "expired")
PUBLISH_MODES = ("human", "auto")
DISCLOSURES = ("pending", "human_reviewed", "not_human_reviewed")
ARTICLE_STATUSES = ("draft", "held", "in_review", "approved", "rejected", "published", "unpublished")
REVISION_ORIGINS = (
    "draft", "humanize", "quality_fix", "regenerate", "human_edit", "import", "internal_links", "update"
)  # fmt: skip
DECISIONS = ("approved", "auto_approved", "rejected", "changes_requested", "links_added")


class Category(Base):
    """One of the client's own categories (from their CMS). publish_mode None means: follow the site's mode."""

    __tablename__ = "categories"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid())
    tenant_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("tenants.id"), nullable=False)
    slug: Mapped[str] = mapped_column(String(100), nullable=False)
    name: Mapped[str] = mapped_column(Text, nullable=False)
    external_id: Mapped[str | None] = mapped_column(Text)
    # What belongs here, in the site owner's words (migration 0006). Used to suggest a category for a story idea.
    description: Mapped[str | None] = mapped_column(Text)
    publish_mode: Mapped[str | None] = mapped_column(String(8))
    publish_mode_set_by: Mapped[str | None] = mapped_column(Text)
    publish_mode_set_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    active: Mapped[bool] = mapped_column(nullable=False, server_default="true")
    # Who writes for this category (migration 0012); empty means the site's default author.
    author_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey("authors.id"))
    created_at: Mapped[dt.datetime] = _now()
    updated_at: Mapped[dt.datetime] = _now()


class Lead(Base):
    __tablename__ = "leads"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid())
    tenant_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("tenants.id"), nullable=False)
    category_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    source_url: Mapped[str] = mapped_column(Text, nullable=False)
    # sha256 of the normalised source URL: the idempotency key (one lead per source item per tenant).
    source_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    title: Mapped[str] = mapped_column(Text, nullable=False)
    summary: Mapped[str | None] = mapped_column(Text)
    score: Mapped[float | None] = mapped_column()
    status: Mapped[str] = mapped_column(String(16), nullable=False, server_default="new")
    # Where it came from (migration 0005). link_only: the outlet's text must never be fetched or used.
    source_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    published_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    outlet: Mapped[str | None] = mapped_column(String(253))
    link_only: Mapped[bool] = mapped_column(nullable=False, server_default="false")
    # Scoring (migration 0006).
    score_reason: Mapped[str | None] = mapped_column(Text)
    suggested_category_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    duplicate_of: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    scored_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    # Research (migration 0007): ready, waiting (for more coverage) or failed.
    research_status: Mapped[str | None] = mapped_column(String(16))
    research_note: Mapped[str | None] = mapped_column(Text)
    researched_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    # The last drafting attempt (migration 0008): why it paused or failed, if it did.
    draft_note: Mapped[str | None] = mapped_column(Text)
    # Retries by the worker (migration 0010): research and drafting share this counter.
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    next_attempt_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    # A new development of this published article (migration 0016): drafting updates it instead of writing anew.
    follow_up_of: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey("articles.id"))
    # "story" (from a feed) or "refresh" (an editor asked to refresh the follow_up_of article; migration 0017).
    kind: Mapped[str] = mapped_column(String(16), nullable=False, server_default="story")
    # Approved with "Urgent" (migration 0011): researched and drafted before other ideas.
    urgent: Mapped[bool] = mapped_column(nullable=False, server_default="false")
    # Who approved the story idea (for example in Slack). Always a person.
    approved_by: Mapped[str | None] = mapped_column(Text)
    approved_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[dt.datetime] = _now()
    updated_at: Mapped[dt.datetime] = _now()


class Article(Base):
    __tablename__ = "articles"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid())
    tenant_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("tenants.id"), nullable=False)
    lead_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    category_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    status: Mapped[str] = mapped_column(String(16), nullable=False, server_default="draft")
    current_revision_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    approved_revision_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    published_revision_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    hold_reason: Mapped[str | None] = mapped_column(Text)
    # What readers are told: "human_reviewed" or "not_human_reviewed" (auto-published); "pending" until approval.
    disclosure: Mapped[str] = mapped_column(String(24), nullable=False, server_default="pending")
    created_at: Mapped[dt.datetime] = _now()
    updated_at: Mapped[dt.datetime] = _now()
    first_published_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    # The byline it went out with (migration 0012).
    author_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey("authors.id"))
    last_published_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))


class ArticleRevision(Base):
    """One version of an article's text. Never updated or deleted."""

    __tablename__ = "article_revisions"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid())
    tenant_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("tenants.id"), nullable=False)
    article_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    number: Mapped[int] = mapped_column(Integer, nullable=False)
    title: Mapped[str] = mapped_column(Text, nullable=False)
    standfirst: Mapped[str | None] = mapped_column(Text)
    body_html: Mapped[str] = mapped_column(Text, nullable=False)
    origin: Mapped[str] = mapped_column(String(16), nullable=False)
    created_by: Mapped[str] = mapped_column(Text, nullable=False)
    # Computed by the database from title, standfirst and body (see newspilot_content_hash).
    content_hash: Mapped[str] = mapped_column(
        String(64), Computed("newspilot_content_hash(title, standfirst, body_html)", persisted=True)
    )
    created_at: Mapped[dt.datetime] = _now()

    __mapper_args__ = {"eager_defaults": True}


class Approval(Base):
    """A person's decision on one exact revision. Never updated or deleted."""

    __tablename__ = "approvals"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid())
    tenant_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("tenants.id"), nullable=False)
    article_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    revision_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    content_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    decision: Mapped[str] = mapped_column(String(20), nullable=False)
    approver: Mapped[str] = mapped_column(Text, nullable=False)
    checklist: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    note: Mapped[str | None] = mapped_column(Text)
    # For "links_added" (migration 0015): the approval carried forward, and its decision.
    carried_from: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey("approvals.id"))
    carries: Mapped[str | None] = mapped_column(String(20))
    decided_at: Mapped[dt.datetime] = _now()


# ── Usage (migration 0004) ─────────────────────────────────────────────────────────────────────────────────────────


class UsageRecord(Base):
    """One call to an AI model or other paid provider. Append-only. Never used to block anything."""

    __tablename__ = "usage_records"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    tenant_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("tenants.id"), nullable=False)
    occurred_at: Mapped[dt.datetime] = _now()
    kind: Mapped[str] = mapped_column(String(16), nullable=False, server_default="llm")
    stage: Mapped[str] = mapped_column(String(32), nullable=False)
    provider: Mapped[str] = mapped_column(String(32), nullable=False)
    model: Mapped[str] = mapped_column(Text, nullable=False)
    variant: Mapped[str | None] = mapped_column(Text)
    key_source: Mapped[str] = mapped_column(String(16), nullable=False)
    article_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    lead_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    prompt_tokens: Mapped[int | None] = mapped_column(Integer)
    completion_tokens: Mapped[int | None] = mapped_column(Integer)
    units: Mapped[int | None] = mapped_column(Integer)
    cost_usd: Mapped[Decimal | None] = mapped_column(Numeric(14, 6))
    latency_ms: Mapped[int | None] = mapped_column(Integer)
    ok: Mapped[bool] = mapped_column(nullable=False)
    error: Mapped[str | None] = mapped_column(Text)
    request_id: Mapped[str | None] = mapped_column(Text)


# ── Sources and outlets (migration 0005) ───────────────────────────────────────────────────────────────────────────

OUTLET_RULES = ("allow", "block", "link_only")


class Source(Base):
    """A feed the site watches for story ideas."""

    __tablename__ = "sources"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid())
    tenant_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("tenants.id"), nullable=False)
    url: Mapped[str] = mapped_column(Text, nullable=False)
    name: Mapped[str | None] = mapped_column(Text)
    kind: Mapped[str] = mapped_column(String(16), nullable=False, server_default="feed")
    enabled: Mapped[bool] = mapped_column(nullable=False, server_default="true")
    etag: Mapped[str | None] = mapped_column(Text)
    last_modified: Mapped[str | None] = mapped_column(Text)
    last_fetched_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    last_status: Mapped[str | None] = mapped_column(String(40))
    last_error: Mapped[str | None] = mapped_column(Text)
    consecutive_failures: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    created_at: Mapped[dt.datetime] = _now()
    updated_at: Mapped[dt.datetime] = _now()


class OutletRule(Base):
    """A site's decision about one outlet (domain): allow, block, or link_only."""

    __tablename__ = "outlet_rules"

    tenant_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("tenants.id"), primary_key=True)
    domain: Mapped[str] = mapped_column(String(253), primary_key=True)
    rule: Mapped[str] = mapped_column(String(16), nullable=False)
    note: Mapped[str | None] = mapped_column(Text)
    # The site owner allows this outlet's own images (a newsroom's press images), migration 0014.
    press_images: Mapped[bool] = mapped_column(nullable=False, server_default="false")
    updated_by: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[dt.datetime] = _now()
    updated_at: Mapped[dt.datetime] = _now()


# ── Research (migration 0007) ──────────────────────────────────────────────────────────────────────────────────────


class ResearchSource(Base):
    """One source gathered for a lead. A link-only source is a citation only: its text is never stored."""

    __tablename__ = "research_sources"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid())
    tenant_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("tenants.id"), nullable=False)
    lead_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    url: Mapped[str] = mapped_column(Text, nullable=False)
    url_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    outlet: Mapped[str] = mapped_column(String(253), nullable=False)
    outlet_name: Mapped[str | None] = mapped_column(Text)
    title: Mapped[str | None] = mapped_column(Text)
    published_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    role: Mapped[str] = mapped_column(String(16), nullable=False)
    link_only: Mapped[bool] = mapped_column(nullable=False, server_default="false")
    body: Mapped[str | None] = mapped_column(Text)
    words: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    fetched_via: Mapped[str] = mapped_column(String(16), nullable=False)
    fetched_at: Mapped[dt.datetime] = _now()


# ── Quality checks (migration 0009) ────────────────────────────────────────────────────────────────────────────────


class ArticleCheck(Base):
    """One quality check of one exact revision. Append-only."""

    __tablename__ = "article_checks"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid())
    tenant_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("tenants.id"), nullable=False)
    article_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    revision_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    content_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    quality_passed: Mapped[bool] = mapped_column(nullable=False)
    gain_passed: Mapped[bool] = mapped_column(nullable=False)
    credit_passed: Mapped[bool] = mapped_column(nullable=False)
    score: Mapped[int | None] = mapped_column(Integer)
    gain: Mapped[int | None] = mapped_column(Integer)
    restated: Mapped[float | None] = mapped_column()
    words: Mapped[int] = mapped_column(Integer, nullable=False)
    outcome: Mapped[str] = mapped_column(String(16), nullable=False)
    reason: Mapped[str | None] = mapped_column(Text)
    findings: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    checked_at: Mapped[dt.datetime] = _now()


# ── Worker (migration 0010) ────────────────────────────────────────────────────────────────────────────────────────


class TenantSchedule(Base):
    """A site's schedule: who is working on it now (a lease), and when it was last scouted."""

    __tablename__ = "tenant_schedule"

    tenant_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("tenants.id"), primary_key=True)
    locked_by: Mapped[str | None] = mapped_column(Text)
    lease_until: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    last_scout_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    last_score_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    last_run_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    last_run_note: Mapped[str | None] = mapped_column(Text)
    last_cms_sync_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    last_indexnow_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))


class LeadNotice(Base):
    """A story idea posted to editors (in Slack for now): where, so it is posted once and removed after a decision."""

    __tablename__ = "lead_notices"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid())
    tenant_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("tenants.id"), nullable=False)
    lead_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("leads.id"), nullable=False)
    via: Mapped[str] = mapped_column(String(16), nullable=False)
    channel: Mapped[str] = mapped_column(Text, nullable=False)
    message_ref: Mapped[str] = mapped_column(Text, nullable=False)
    posted_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    cleared_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))


class Author(Base):
    """One of the site's real authors, mirrored from the CMS. is_demo: the placeholder seeded at installation."""

    __tablename__ = "authors"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid())
    tenant_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("tenants.id"), nullable=False)
    external_id: Mapped[str] = mapped_column(Text, nullable=False)
    name: Mapped[str] = mapped_column(Text, nullable=False)
    slug: Mapped[str | None] = mapped_column(Text)
    is_default: Mapped[bool] = mapped_column(nullable=False, server_default="false")
    is_demo: Mapped[bool] = mapped_column(nullable=False, server_default="false")
    active: Mapped[bool] = mapped_column(nullable=False, server_default="true")
    created_at: Mapped[dt.datetime] = _now()
    updated_at: Mapped[dt.datetime] = _now()


class ArticlePublication(Base):
    """The CMS item an article was written to, the revision sent, and what the CMS last said about it."""

    __tablename__ = "article_publications"

    article_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("articles.id"), primary_key=True)
    tenant_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("tenants.id"), nullable=False)
    target: Mapped[str] = mapped_column(String(16), nullable=False)
    external_id: Mapped[str] = mapped_column(Text, nullable=False)
    slug: Mapped[str] = mapped_column(Text, nullable=False)
    sent_revision_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    remote_status: Mapped[str] = mapped_column(String(16), nullable=False)
    remote_updated_at: Mapped[str | None] = mapped_column(Text)
    last_error: Mapped[str | None] = mapped_column(Text)
    # A Directus content version holding an update for an editor to promote (migration 0016).
    update_version: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[dt.datetime] = _now()
    synced_at: Mapped[dt.datetime] = _now()


class ArticleImage(Base):
    """An image chosen for an article, with its provenance and licence. Never rewritten; replaced by a new row."""

    __tablename__ = "article_images"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid())
    tenant_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("tenants.id"), nullable=False)
    article_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("articles.id"), nullable=False)
    origin: Mapped[str] = mapped_column(String(16), nullable=False)
    page_url: Mapped[str | None] = mapped_column(Text)
    file_url: Mapped[str | None] = mapped_column(Text)
    title: Mapped[str | None] = mapped_column(Text)
    creator: Mapped[str | None] = mapped_column(Text)
    licence: Mapped[str] = mapped_column(Text, nullable=False)
    licence_url: Mapped[str | None] = mapped_column(Text)
    credit: Mapped[str] = mapped_column(Text, nullable=False)
    alt: Mapped[str | None] = mapped_column(Text)
    width: Mapped[int | None] = mapped_column(Integer)
    height: Mapped[int | None] = mapped_column(Integer)
    sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    ai_generated: Mapped[bool] = mapped_column(nullable=False, server_default="false")
    check_result: Mapped[str] = mapped_column(String(16), nullable=False)
    check_note: Mapped[str | None] = mapped_column(Text)
    directus_file_id: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(16), nullable=False, server_default="current")
    created_at: Mapped[dt.datetime] = _now()


class ArticleImageState(Base):
    """What image an article has now, and when the next search for a licensed photo is due."""

    __tablename__ = "article_image_state"

    article_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("articles.id"), primary_key=True)
    tenant_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("tenants.id"), nullable=False)
    has: Mapped[str] = mapped_column(String(8), nullable=False)
    searches: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    next_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    note: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[dt.datetime] = _now()
    updated_at: Mapped[dt.datetime] = _now()


class ArticleLink(Base):
    """An internal link the engine added: forward (in a new article) or backlink (from an older one to a new one)."""

    __tablename__ = "article_links"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid())
    tenant_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("tenants.id"), nullable=False)
    from_article: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("articles.id"), nullable=False)
    to_article: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("articles.id"), nullable=False)
    anchor: Mapped[str] = mapped_column(Text, nullable=False)
    kind: Mapped[str] = mapped_column(String(8), nullable=False)
    revision_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    created_at: Mapped[dt.datetime] = _now()


class ArticleLinkState(Base):
    __tablename__ = "article_link_state"

    article_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("articles.id"), primary_key=True)
    tenant_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("tenants.id"), nullable=False)
    forward_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    backlinks_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))


class PanelUser(Base):
    """Someone who can sign in to a site's admin panel. Only a scrypt hash of the password is stored."""

    __tablename__ = "panel_users"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid())
    tenant_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("tenants.id"), nullable=False)
    email: Mapped[str] = mapped_column(Text, nullable=False)
    name: Mapped[str] = mapped_column(Text, nullable=False)
    password_hash: Mapped[str] = mapped_column(Text, nullable=False)
    role: Mapped[str] = mapped_column(String(8), nullable=False)
    active: Mapped[bool] = mapped_column(nullable=False, server_default="true")
    last_login_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[dt.datetime] = _now()
    updated_at: Mapped[dt.datetime] = _now()


class PanelSession(Base):
    """A signed-in browser. Only a hash of the session token is stored."""

    __tablename__ = "panel_sessions"

    token_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    tenant_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("tenants.id"), nullable=False)
    user_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("panel_users.id"), nullable=False)
    csrf: Mapped[str] = mapped_column(String(64), nullable=False)
    expires_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    created_at: Mapped[dt.datetime] = _now()


# ── Newsletter (migration 0018) ────────────────────────────────────────────────────────────────────────────────────


class NewsletterSubscriber(Base):
    """A reader who signed up on the website: pending until they confirm (double opt-in), then confirmed."""

    __tablename__ = "newsletter_subscribers"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid())
    tenant_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("tenants.id"), nullable=False)
    email: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, server_default="pending")
    confirm_sent_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    confirmed_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    unsubscribed_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[dt.datetime] = _now()
    updated_at: Mapped[dt.datetime] = _now()


class NewsletterIssue(Base):
    """One digest period (a day or a week in the site's time zone): sent, skipped or failed, once."""

    __tablename__ = "newsletter_issues"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid())
    tenant_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("tenants.id"), nullable=False)
    period: Mapped[str] = mapped_column(String(16), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    subject: Mapped[str | None] = mapped_column(Text)
    articles: Mapped[list[Any]] = mapped_column(JSONB, nullable=False, server_default="[]")
    sent_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    note: Mapped[str | None] = mapped_column(Text)
    decided_by: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[dt.datetime] = _now()
    finished_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))


class NewsletterDelivery(Base):
    """An issue sent to one subscriber, so a send that was interrupted never sends twice."""

    __tablename__ = "newsletter_deliveries"

    issue_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("newsletter_issues.id"),
                                                primary_key=True)  # fmt: skip
    subscriber_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("newsletter_subscribers.id"),
                                                     primary_key=True)  # fmt: skip
    tenant_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("tenants.id"), nullable=False)
    sent_at: Mapped[dt.datetime] = _now()


class ApiKey(Base):
    """A key for the site's read-only articles API (newspilot.api). Only its hash is kept (migration 0019)."""

    __tablename__ = "api_keys"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid())
    tenant_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("tenants.id"), nullable=False)
    name: Mapped[str] = mapped_column(Text, nullable=False)
    prefix: Mapped[str] = mapped_column(String(16), nullable=False)
    hash: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    created_by: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[dt.datetime] = _now()
    last_used_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))


class ArticleFeed(Base):
    """Each article's last published state, and the number of its latest change (the API's changes feed)."""

    __tablename__ = "article_feed"

    article_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("articles.id"), primary_key=True)
    tenant_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("tenants.id"), nullable=False)
    fingerprint: Mapped[str] = mapped_column(Text, nullable=False)
    live: Mapped[bool] = mapped_column(nullable=False)
    kind: Mapped[str] = mapped_column(String(24), nullable=False)
    seq: Mapped[int] = mapped_column(BigInteger, nullable=False)
    changed_at: Mapped[dt.datetime] = _now()

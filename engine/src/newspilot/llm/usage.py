# SPDX-License-Identifier: AGPL-3.0-only
"""Usage records: what each model or provider call cost, and for which article or lead.

Records are written in their own short transaction, so they survive even if the step that made the call fails and
rolls back. That is exactly when it matters to know what was spent. Nothing is ever blocked on these records.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from sqlalchemy import or_, select
from sqlalchemy.orm import Session, sessionmaker

from newspilot.db.models import Article, UsageRecord
from newspilot.tenancy import current_context, tenant_session


@contextmanager
def independent_session(session: Session) -> Iterator[Session]:
    """A separate transaction for the same tenant and actor, which commits whatever the caller's transaction does."""
    ctx = current_context(session)
    with tenant_session(sessionmaker(bind=session.get_bind()), ctx) as other:
        yield other


def record(session: Session, **fields: Any) -> None:
    """Write one usage record (fields as in UsageRecord). If it cannot be written, the error propagates: losing cost
    records silently would make the per-article cost wrong."""
    ctx = current_context(session)
    with independent_session(session) as s:
        s.add(UsageRecord(tenant_id=ctx.tenant_id, **fields))


@dataclass
class UsageSummary:
    calls: int = 0
    failed_calls: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    cost_usd: Decimal = Decimal("0")
    # False when a provider did not report the cost of some call, so cost_usd is a lower bound.
    cost_complete: bool = True
    models: dict[str, set[str]] = field(default_factory=dict)  # stage -> models used
    variants: set[str] = field(default_factory=set)
    key_sources: set[str] = field(default_factory=set)


def summarize(rows: list[UsageRecord]) -> UsageSummary:
    out = UsageSummary()
    for r in rows:
        out.calls += 1
        out.failed_calls += 0 if r.ok else 1
        out.prompt_tokens += r.prompt_tokens or 0
        out.completion_tokens += r.completion_tokens or 0
        if r.cost_usd is not None:
            out.cost_usd += r.cost_usd
        elif r.ok or r.prompt_tokens:
            out.cost_complete = False  # a call that ran but reported no cost
        out.models.setdefault(r.stage, set()).add(r.model)
        if r.variant:
            out.variants.add(r.variant)
        out.key_sources.add(r.key_source)
    return out


def for_article(session: Session, article_id: uuid.UUID) -> UsageSummary:
    """Everything spent on an article, including the work on its lead before the article existed."""
    current_context(session)
    lead_id = session.scalar(select(Article.lead_id).where(Article.id == article_id))
    cond = UsageRecord.article_id == article_id
    if lead_id is not None:
        cond = or_(cond, (UsageRecord.lead_id == lead_id) & UsageRecord.article_id.is_(None))
    return summarize(list(session.scalars(select(UsageRecord).where(cond).order_by(UsageRecord.id))))

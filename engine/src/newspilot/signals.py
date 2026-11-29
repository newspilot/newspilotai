# SPDX-License-Identifier: AGPL-3.0-only
"""Quality and cost signals per article, for comparing models and prompt variants.

- edit_share: how much of the AI's text a person changed before approving it (0.0 means approved as written).
  It is one of the most honest quality signals there is, and it costs nothing to collect.
- report(): one article's outcome (status, how it was approved, disclosure), its edit share, and what it cost
  (llm.usage), with the models and variants that produced it.

Assigning variants and deciding which one wins is up to whoever runs the experiment (for example the hosted
service's model router). The core only records what happened.
"""

from __future__ import annotations

import difflib
import html
import re
import uuid
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.orm import Session

from newspilot.db.models import Approval, Article, ArticleRevision
from newspilot.llm.usage import UsageSummary, for_article
from newspilot.tenancy import current_context, is_human

_TAG = re.compile(r"<[^>]+>")


def _words(rev: ArticleRevision) -> list[str]:
    text = " ".join(filter(None, [rev.title, rev.standfirst, _TAG.sub(" ", rev.body_html)]))
    return html.unescape(text).split()


def edit_share(session: Session, article_id: uuid.UUID) -> float | None:
    """The share of words a person changed between the last machine-written revision and the approved one.

    None if no person has approved the article yet. Auto-approved articles have no human edit to measure.
    """
    current_context(session)
    approved_rev_id = session.scalar(
        select(Approval.revision_id)
        .where(Approval.article_id == article_id, Approval.decision == "approved")
        .order_by(Approval.decided_at.desc())
        .limit(1)
    )
    if approved_rev_id is None:
        return None
    approved = session.get(ArticleRevision, approved_rev_id)
    machine = session.scalars(
        select(ArticleRevision)
        .where(ArticleRevision.article_id == article_id, ArticleRevision.number <= approved.number)
        .order_by(ArticleRevision.number.desc())
    ).all()
    baseline = next((r for r in machine if not is_human(r.created_by)), None)
    if baseline is None or baseline.id == approved.id:
        return 0.0
    return round(1.0 - difflib.SequenceMatcher(None, _words(baseline), _words(approved), autojunk=False).ratio(), 4)


@dataclass(frozen=True)
class ArticleReport:
    article_id: uuid.UUID
    status: str
    approval: str | None  # "human", "auto" or None
    disclosure: str
    edit_share: float | None
    usage: UsageSummary


def report(session: Session, article_id: uuid.UUID) -> ArticleReport:
    current_context(session)
    article = session.get(Article, article_id)
    if article is None:
        raise LookupError(f"article {article_id} not found")
    decisions = set(session.scalars(select(Approval.decision).where(Approval.article_id == article_id)))
    approval = "human" if "approved" in decisions else "auto" if "auto_approved" in decisions else None
    return ArticleReport(
        article_id=article_id,
        status=article.status,
        approval=approval,
        disclosure=article.disclosure,
        edit_share=edit_share(session, article_id),
        usage=for_article(session, article_id),
    )

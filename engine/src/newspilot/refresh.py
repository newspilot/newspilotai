# SPDX-License-Identifier: AGPL-3.0-only
"""Refreshing an article: an editor pastes the address of a published article in the admin panel, and the engine
looks for fresh reporting on it and makes it better and current.

1. **The request** (`request`): only an article NewsPilot AI wrote and published on this site can be refreshed,
   one refresh at a time, and only while no other change to it is waiting. The person who asks is recorded as
   approving the idea, like approving a story idea.
2. **Research** (`research`): recent coverage of the article's subject from the search provider, since the article
   was published (at least REFRESH_MIN_DAYS and at most REFRESH_MAX_DAYS back). The site's own pages, blocked
   outlets and sources the article already used are left out, and outlet rules apply as for any story. With no
   readable new report, nothing changes: the refresh ends as "nothing new", and the article is left as it is.
3. **Writing** (followups.draft_update with REFRESH_RULES): new developments come first in an "Update:" paragraph;
   otherwise the article gains the context the new sources give, and its writing is tightened. Only what the
   article or the sources support. If the sources add nothing worth changing, the model says so and nothing changes.
4. **Checks and approval** are those of a follow-up: the quality gate checks the new revision against the old and the
   new sources, and in human mode it waits in Directus as a content version until an editor promotes it.

Refreshes run only when a person asks; nothing is refreshed on a schedule.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import hashlib
import re
import uuid
from urllib.parse import urlsplit

from sqlalchemy import func, select

from newspilot import audit, leads, sources
from newspilot.db.models import Article, ArticlePublication, ArticleRevision, Category, Lead, Tenant
from newspilot.research import (
    MAX_BODY_CHARS,
    MAX_SOURCES,
    MIN_OTHER_WORDS,
    SEARCH_RESULTS,
    Found,
    ResearchResult,
    relevant,
    store,
)
from newspilot.research import pack as research_pack
from newspilot.search import SearchProvider
from newspilot.tenancy import TenantContext, current_context, is_human, tenant_session

REFRESH_MIN_DAYS = 14
REFRESH_MAX_DAYS = 90
PENDING = ("approved", "drafting")


class RefreshError(ValueError):
    """The address cannot be refreshed; the message says why, for the person who pasted it."""


def _host(value: str) -> str:
    return value.lower().strip().removeprefix("www.")


def find(session, url: str) -> tuple[Article, ArticlePublication]:
    """The live article NewsPilot AI published at this address on this site."""
    tenant = session.get(Tenant, current_context(session).tenant_id)
    text = (url or "").strip()
    if not text:
        raise RefreshError("Paste the address of an article on your site.")
    parts = urlsplit(text if "://" in text or text.startswith("/") else f"https://{text}")
    if parts.scheme not in ("http", "https", ""):
        raise RefreshError("That is not a web address.")
    if parts.netloc:
        if not tenant.domain:
            raise RefreshError(
                "This site has no domain set, so paste the article's path instead, for example /news/my-article."
            )
        if _host(parts.hostname or "") != _host(tenant.domain):
            raise RefreshError(f"That address is not on this site ({tenant.domain}).")
    path = [p for p in parts.path.split("/") if p]
    if len(path) != 2:
        raise RefreshError("That is not an article address. It should look like /category/article-name.")
    section, slug = path
    rows = session.execute(
        select(Article, ArticlePublication, Category.slug)
        .join(ArticlePublication, ArticlePublication.article_id == Article.id)
        .outerjoin(Category, Category.id == Article.category_id)
        .where(ArticlePublication.slug == slug)
    ).all()
    match = [(a, p) for a, p, cat in rows if (cat or "article") == section]
    if not match:
        raise RefreshError(
            "No article NewsPilot AI published has that address. Only articles NewsPilot AI wrote can be refreshed."
        )
    art, pub = match[0]
    if art.status != "published":
        raise RefreshError(f"This article is not live as it is now ({art.status.replace('_', ' ')}), so it cannot be "
                           "refreshed. Finish the change waiting for it first.")  # fmt: skip
    if pub.update_version:
        raise RefreshError("An update to this article is already waiting in Directus. Promote or delete it first.")
    return art, pub


def request(session, url: str) -> Lead:
    """A person asks for a refresh. It is recorded as their approval of the idea, and the worker does the rest."""
    actor = current_context(session).actor
    if not is_human(actor):
        raise PermissionError(f"{actor!r} is not a person; only a person can ask for a refresh")
    art, pub = find(session, url)
    busy = session.scalar(
        select(Lead.id).where(Lead.follow_up_of == art.id, Lead.status.in_(PENDING)).with_for_update()
    )
    if busy:
        raise RefreshError("This article is already being refreshed or updated. Wait for that to finish.")
    rev = session.get(ArticleRevision, art.current_revision_id)
    tenant = session.get(Tenant, art.tenant_id)
    path = urlsplit(url.strip() if "://" in url else f"https://x{url.strip()}").path
    address = f"https://{tenant.domain}{path}" if tenant.domain else path
    lead = Lead(
        tenant_id=art.tenant_id,
        kind="refresh",
        follow_up_of=art.id,
        category_id=art.category_id,
        source_url=address,
        # One idea per request: refreshing the same article again later is a new request.
        source_hash=hashlib.sha256(f"refresh:{uuid.uuid4()}".encode()).hexdigest(),
        title=rev.title,
        outlet=_host(tenant.domain) if tenant.domain else None,
        status="approved",
        approved_by=actor,
        approved_at=func.now(),
        score_reason="refresh requested",
    )
    session.add(lead)
    session.flush()
    audit.record(session, "article.refresh_requested", target_type="article", target_id=str(art.id),
                 details={"lead_id": str(lead.id), "slug": pub.slug})  # fmt: skip
    return lead


def _known(session, art: Article, body: str) -> set[str]:
    """Sources the article already used: its own research, earlier updates' research, and the links in its text."""
    lead_ids = [art.lead_id] if art.lead_id else []
    lead_ids += list(session.scalars(select(Lead.id).where(Lead.follow_up_of == art.id, Lead.status == "drafted")))
    known = set()
    for lead_id in lead_ids:
        known |= {src.url_hash for src in research_pack(session, lead_id)}
    for href in re.findall(r'href="(https?://[^"]+)"', body):
        with contextlib.suppress(ValueError):
            known.add(leads.source_hash(href))
    return known


def research(sessions, ctx: TenantContext, lead_id: uuid.UUID, *, search: SearchProvider) -> ResearchResult:
    """Fresh reporting for a refresh. Search errors are raised, so the worker tries again later."""
    with tenant_session(sessions, ctx) as s:
        lead = s.get(Lead, lead_id)
        art = s.get(Article, lead.follow_up_of)
        rev = s.get(ArticleRevision, art.current_revision_id)
        title, known = rev.title, _known(s, art, rev.body_html)
        since = art.first_published_at or art.created_at
        age = (dt.datetime.now(dt.UTC) - since).days + 1
        days = max(REFRESH_MIN_DAYS, min(REFRESH_MAX_DAYS, age))
        rules = sources.rules_map(s)
        own = _host(lead.outlet or "")
    with tenant_session(sessions, ctx) as s:
        results = search.news(s, title, days=days, limit=SEARCH_RESULTS, lead_id=lead_id)

    by_outlet: dict[str, Found] = {}
    for r in results:
        try:
            key = leads.source_hash(r.url)
        except ValueError:
            continue
        rule = sources.rule_for(rules, r.outlet)
        if key in known or rule == "block" or (own and _host(r.outlet) == own) or not relevant(title, r.title, r.text):
            continue
        cited = rule == "link_only"  # kept as a citation only: its text is never stored or used
        cand = Found(url=r.url, outlet=r.outlet, role="official" if rule == "allow" else "related", title=r.title,
                     published_at=r.published_at, text="" if cited else r.text[:MAX_BODY_CHARS],
                     fetched_via="none" if cited else "search", link_only=cited)  # fmt: skip
        best = by_outlet.get(r.outlet)
        if best is None or cand.words > best.words:
            by_outlet[r.outlet] = cand
    found = sorted(by_outlet.values(), key=lambda f: (f.role != "official", -f.words))[:MAX_SOURCES]
    readable = [f for f in found if not f.link_only and f.words >= MIN_OTHER_WORDS]
    if readable:
        status, note = "ready", f"{len(readable)} new report(s) from the last {days} days"
    else:
        status, note = "nothing_new", f"nothing new: no fresh reporting of {MIN_OTHER_WORDS}+ words in {days} days"
    store(sessions, ctx, lead_id, found, status, note, len(readable))
    if status == "nothing_new":
        finish(sessions, ctx, lead_id, "nothing new: no fresh reporting found, so the article was left as it is")
    return ResearchResult(lead_id, status, note, found)


def finish(sessions, ctx: TenantContext, lead_id: uuid.UUID, note: str) -> None:
    """End a refresh without changing the article."""
    with tenant_session(sessions, ctx) as s:
        row = s.scalars(select(Lead).where(Lead.id == lead_id).with_for_update()).one()
        row.status, row.draft_note, row.updated_at = "expired", note[:1000], func.now()
        audit.record(s, "article.refresh_unchanged", target_type="article", target_id=str(row.follow_up_of),
                     details={"lead_id": str(lead_id), "note": note[:300]})  # fmt: skip


def recent(session, limit: int = 20) -> list[dict]:
    """Recent refreshes for the admin panel, newest first, with where each one is now."""
    rows = session.execute(
        select(Lead, Article, ArticlePublication)
        .join(Article, Article.id == Lead.follow_up_of)
        .outerjoin(ArticlePublication, ArticlePublication.article_id == Article.id)
        .where(Lead.kind == "refresh")
        .order_by(Lead.created_at.desc())
        .limit(limit)
    ).all()
    out = []
    for lead, art, pub in rows:
        if lead.status == "approved" and lead.research_status is None:
            state = "Looking for fresh reporting"
        elif lead.status in PENDING:
            state = "Writing the refresh"
        elif lead.status == "expired":
            state = "Left as it is" if (lead.draft_note or "").startswith("nothing") else "Stopped"
        elif pub is not None and pub.update_version:
            state = "Ready for review in Directus"
        elif art.status == "held":
            state = "Held for an editor"
        elif art.status == "published":
            state = "Done"
        else:
            state = "Being checked"
        note = lead.draft_note if lead.status in ("expired", "approved") else None
        if art.status == "held" and lead.status == "drafted":
            note = art.hold_reason
        out.append({"title": lead.title, "address": lead.source_url, "asked_by": lead.approved_by,
                    "asked_at": lead.created_at, "state": state, "note": note})  # fmt: skip
    return out

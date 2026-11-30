# SPDX-License-Identifier: AGPL-3.0-only
"""Research: gather the sources a story will be written from, for a lead an editor has approved.

1. **The original report** (the page the lead came from) is read with newspilot.fetch: public addresses only, and
   robots.txt respected. The search provider's crawler is used instead only when the direct fetch failed for a
   technical reason (network, server error, size, or a page with no readable text). It is never used to get round a
   site's own "no": robots.txt, 401, 403, 429 or 451. A page that sends `tdm-reservation: 1` is kept as a citation
   only.
2. **Related coverage** comes from the search provider (recent news for the headline).
3. **Outlet rules** apply to every source: "block" is dropped. "link_only" is kept as a citation, and its text is
   never stored or used. "allow" is marked "official": an outlet the site trusts, credited for its own facts.
4. **Relevance:** a result must share at least two longer words with the headline. Where the headline gives too
   few words to judge (short headlines, and scripts written without spaces), nothing is filtered out.
5. **Independence:** one source per outlet. The original's outlet never counts as a second, independent source.
6. **Enough to write from?** Either a readable original of 300+ words and at least one independent report of 150+
   words, or at least two independent reports of 150+ words. Otherwise the lead is "waiting" for more coverage
   rather than becoming a thin article, and research can be run again later.

The network calls happen outside database transactions. Results replace the lead's earlier research, if any.
"""

from __future__ import annotations

import datetime as dt
import re
import uuid
from dataclasses import dataclass, field

from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session, sessionmaker

from newspilot import audit, leads, sources
from newspilot.db.models import Lead, ResearchSource
from newspilot.extract import decode, page_from_html
from newspilot.fetch import Fetcher, FetchError, host_of
from newspilot.search import SearchError, SearchProvider
from newspilot.tenancy import TenantContext, tenant_session

MIN_ORIGINAL_WORDS = 300
MIN_OTHER_WORDS = 150
MIN_READABLE_WORDS = 80
MAX_BODY_CHARS = 20_000
SEARCH_DAYS = 14
SEARCH_RESULTS = 8
MAX_SOURCES = 8
# Direct-fetch failures after which the provider's crawler may be tried. Anything else is the site saying no.
FALLBACK_REASONS = {"network", "too_large", "too_many_redirects"}
_WORD = re.compile(r"\w{4,}", re.UNICODE)


class ResearchError(RuntimeError):
    """Research cannot run for this lead (for example, it has not been approved)."""


@dataclass
class Found:
    url: str
    outlet: str
    role: str
    outlet_name: str | None = None
    title: str | None = None
    published_at: dt.datetime | None = None
    text: str = ""
    link_only: bool = False
    fetched_via: str = "none"

    @property
    def words(self) -> int:
        return 0 if self.link_only else len(self.text.split())


@dataclass
class ResearchResult:
    lead_id: uuid.UUID
    status: str  # ready or waiting
    note: str
    sources: list[Found] = field(default_factory=list)


def _words(text: str) -> set[str]:
    return {w.lower() for w in _WORD.findall(text or "")}


def relevant(headline: str, title: str, text: str) -> bool:
    wanted = _words(headline)
    if len(wanted) < 3:
        return True  # too little to judge: do not filter
    return len(wanted & _words(f"{title} {text[:3000]}")) >= 2


def _read_original(sessions, ctx, lead: dict, rules: dict[str, str], fetcher: Fetcher, search: SearchProvider) -> Found:
    url, outlet = lead["source_url"], lead["outlet"] or host_of(lead["source_url"])
    found = Found(url=url, outlet=outlet, role="original", title=lead["title"], published_at=lead["published_at"])
    rule = sources.rule_for(rules, outlet)
    if lead["link_only"] or rule == "link_only":
        found.link_only = True
        return found
    fallback = False
    try:
        fetched = fetcher.get(url)
        if fetched.tdm_reserved:
            found.link_only = True
            return found
        page = page_from_html(decode(fetched.content, fetched.headers.get("content-type", "")))
        found.outlet_name, found.title = page.site_name, page.title or found.title
        found.published_at = found.published_at or page.published_at
        if page.words >= MIN_READABLE_WORDS:
            found.text, found.fetched_via = page.text[:MAX_BODY_CHARS], "direct"
            return found
        fallback = True  # fetched, but no readable text (for example a page built by JavaScript)
    except FetchError as e:
        fallback = e.reason in FALLBACK_REASONS or e.reason.startswith("http_5")
    if fallback:
        try:
            with tenant_session(sessions, ctx) as s:
                text = search.contents(s, url, lead_id=lead["id"]) or ""
        except SearchError:
            text = ""
        if len(text.split()) >= MIN_READABLE_WORDS:
            found.text, found.fetched_via = text[:MAX_BODY_CHARS], "search"
    return found


def run_for_lead(
    sessions: sessionmaker[Session],
    ctx: TenantContext,
    lead_id: uuid.UUID,
    *,
    fetcher: Fetcher,
    search: SearchProvider,
) -> ResearchResult:
    with tenant_session(sessions, ctx) as s:
        row = s.get(Lead, lead_id)
        if row is None:
            raise ResearchError(f"lead {lead_id} not found")
        if row.status not in ("approved", "drafting"):
            raise ResearchError(f"research runs for approved leads; this one is {row.status}")
        refreshing = row.kind == "refresh"
    if refreshing:
        from newspilot import refresh

        return refresh.research(sessions, ctx, lead_id, search=search)
    with tenant_session(sessions, ctx) as s:
        row = s.get(Lead, lead_id)
        lead = {
            "id": row.id,
            "source_url": row.source_url,
            "outlet": row.outlet,
            "title": row.title,
            "published_at": row.published_at,
            "link_only": row.link_only,
        }
        rules = sources.rules_map(s)

    original = _read_original(sessions, ctx, lead, rules, fetcher, search)
    notes: list[str] = []
    try:
        with tenant_session(sessions, ctx) as s:
            results = search.news(s, lead["title"], days=SEARCH_DAYS, limit=SEARCH_RESULTS, lead_id=lead_id)
    except Exception as e:  # no key, an outage: research continues with what it has, and says so
        results = []
        notes.append(f"news search unavailable ({type(e).__name__})")

    original_key = leads.source_hash(original.url)
    by_outlet: dict[str, Found] = {}
    for r in results:
        try:
            if leads.source_hash(r.url) == original_key:
                continue
        except ValueError:
            continue
        rule = sources.rule_for(rules, r.outlet)
        if rule == "block" or r.outlet == original.outlet:
            continue
        if not relevant(lead["title"], r.title, r.text):
            continue
        cand = Found(
            url=r.url,
            outlet=r.outlet,
            role="official" if rule == "allow" else "related",
            title=r.title,
            published_at=r.published_at,
            text=r.text[:MAX_BODY_CHARS],
            fetched_via="search",
            link_only=rule == "link_only",
        )
        if cand.link_only:
            cand.text, cand.fetched_via = "", "none"
        best = by_outlet.get(r.outlet)
        if best is None or cand.words > best.words:
            by_outlet[r.outlet] = cand
    others = sorted(by_outlet.values(), key=lambda f: (f.role != "official", -f.words))[: MAX_SOURCES - 1]

    full_others = [f for f in others if not f.link_only and f.words >= MIN_OTHER_WORDS]
    if original.words >= MIN_ORIGINAL_WORDS and full_others:
        status, why = "ready", f"original report ({original.words} words) and {len(full_others)} independent report(s)"
    elif len(full_others) >= 2:
        status, why = "ready", f"{len(full_others)} independent reports"
    else:
        status = "waiting"
        why = (
            f"waiting for more coverage: the original has {original.words} readable words"
            + (" (link-only)" if original.link_only else "")
            + f", and {len(full_others)} independent report(s) of {MIN_OTHER_WORDS}+ words"
        )
    note = "; ".join([why, *notes])
    found = [original, *others]

    store(sessions, ctx, lead_id, found, status, note, len(full_others) + (1 if original.words else 0))
    return ResearchResult(lead_id, status, note, found)


def store(sessions, ctx: TenantContext, lead_id: uuid.UUID, found: list[Found], status: str, note: str,
          readable: int) -> None:  # fmt: skip
    """Replace the lead's research with these sources, and record the outcome."""
    with tenant_session(sessions, ctx) as s:
        s.execute(delete(ResearchSource).where(ResearchSource.lead_id == lead_id))
        for f in found:
            s.add(
                ResearchSource(
                    tenant_id=ctx.tenant_id,
                    lead_id=lead_id,
                    url=f.url,
                    url_hash=leads.source_hash(f.url),
                    outlet=f.outlet,
                    outlet_name=f.outlet_name,
                    title=f.title,
                    published_at=f.published_at,
                    role=f.role,
                    link_only=f.link_only,
                    body=None if f.link_only else (f.text or None),
                    words=f.words,
                    fetched_via=f.fetched_via,
                )
            )
        row = s.scalars(select(Lead).where(Lead.id == lead_id).with_for_update()).one()
        row.research_status, row.research_note = status, note[:1000]
        row.researched_at = row.updated_at = func.now()
        s.flush()
        audit.record(
            s,
            "lead.researched",
            target_type="lead",
            target_id=str(lead_id),
            details={
                "status": status,
                "sources": len(found),
                "readable": readable,
            },
        )


def pack(session: Session, lead_id: uuid.UUID) -> list[ResearchSource]:
    """The stored sources for a lead: the original first, then official and related ones."""
    rows = list(session.scalars(select(ResearchSource).where(ResearchSource.lead_id == lead_id)))
    order = {"original": 0, "official": 1, "related": 2}
    return sorted(rows, key=lambda r: (order[r.role], -r.words))

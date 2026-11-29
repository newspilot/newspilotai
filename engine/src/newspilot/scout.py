# SPDX-License-Identifier: AGPL-3.0-only
"""Scouting: read a site's sources and turn new, fresh feed items into leads (story ideas).

For each enabled source:
1. Fetch the feed with newspilot.fetch: public addresses only, robots.txt respected, conditional request. The
   network call happens outside any database transaction.
2. Skip items that are not usable: no title or link, not a web address, a blocked outlet, already a lead, or not
   fresh. "Not fresh" means published more than scout.max_age_hours ago or, for undated items, a full date in the
   address from before last year. Some feeds mix years-old articles in with new ones.
3. Create a lead for each remaining item. Leads are idempotent by normalised source address, so running the scout
   twice never duplicates them. Items from a link-only outlet (by outlet rule, or because the feed opted out of text
   and data mining) are marked link_only, so later steps never fetch or reuse their text.

Scoring (which ideas go to an editor) is the next step and is not done here. The engine makes no assumption about
the language of a site or its sources.
"""

from __future__ import annotations

import calendar
import datetime as dt
import html
import re
import uuid
from collections import Counter
from dataclasses import dataclass, field
from urllib.parse import urljoin, urlsplit

import feedparser
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from newspilot import leads, settings, sources
from newspilot.db.models import Lead, Source
from newspilot.fetch import Fetcher, FetchError, host_of
from newspilot.tenancy import TenantContext, tenant_session

MAX_ENTRIES_PER_SOURCE = 50
_TAG = re.compile(r"<[^>]+>")
_SPACE = re.compile(r"\s+")
_MONTH = r"(?:jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*"
_URL_DATES = [
    re.compile(_MONTH + r"[-_/](\d{1,2})[-_/,]*(20\d{2})(?!\d)", re.I),  # march-26-2023
    re.compile(r"(?<!\d)(\d{1,2})[-_/]" + _MONTH + r"[-_/](20\d{2})(?!\d)", re.I),  # 26-march-2023
    re.compile(r"(?<!\d)(20\d{2})[-_/](\d{2})[-_/](\d{2})(?!\d)"),  # 2023/03/26, 2023-03-26
]


@dataclass
class ScoutResult:
    source_id: uuid.UUID
    status: str  # ok, not_modified, failed, skipped
    new_leads: int = 0
    skipped: Counter = field(default_factory=Counter)
    error: str | None = None


def clean_text(value: str, limit: int) -> str:
    return _SPACE.sub(" ", html.unescape(_TAG.sub(" ", value or ""))).strip()[:limit]


def entry_time(entry) -> dt.datetime | None:
    for key in ("published_parsed", "updated_parsed"):
        t = entry.get(key)
        if t:
            try:
                return dt.datetime.fromtimestamp(calendar.timegm(t), tz=dt.UTC)
            except (TypeError, ValueError, OverflowError):
                continue
    return None


def url_date_years(link: str) -> list[int]:
    years = []
    for rx in _URL_DATES:
        for m in rx.finditer(link or ""):
            years.append(int(next(g for g in m.groups() if g and len(g) == 4)))
    return years


def stale_reason(published: dt.datetime | None, link: str, now: dt.datetime, max_age_hours: int) -> str:
    """Why an item is not fresh, or "" when it is."""
    if published is not None:
        age = now - published
        return f"{age.days} days old" if age > dt.timedelta(hours=max_age_hours) else ""
    # No date in the feed. A full date in the address before last year means old news. A year alone is not enough:
    # an address about "...-in-2018-..." can be today's news about 2018.
    for year in url_date_years(link):
        if year < now.year - 1:
            return f"from {year}"
    return ""


def run_source(
    sessions: sessionmaker[Session],
    ctx: TenantContext,
    source_id: uuid.UUID,
    fetcher: Fetcher,
    *,
    now: dt.datetime | None = None,
) -> ScoutResult:
    result = ScoutResult(source_id, "ok")
    with tenant_session(sessions, ctx) as s:
        src = sources.get(s, source_id)
        if src is None or not src.enabled:
            result.status = "skipped"
            return result
        url, etag, last_modified = src.url, src.etag, src.last_modified
        rules = sources.rules_map(s)
        max_age = settings.get(s, "scout.max_age_hours")
        if sources.rule_for(rules, url) == "block":
            result.status, result.error = "skipped", "the feed's outlet is blocked"
            return result

    try:
        fetched = fetcher.get(url, etag=etag, last_modified=last_modified)  # outside any transaction
    except FetchError as e:
        _record(sessions, ctx, source_id, status=f"failed:{e.reason}", error=str(e), failed=True)
        result.status, result.error = "failed", str(e)
        return result
    if fetched.not_modified:
        _record(sessions, ctx, source_id, status="not_modified")
        result.status = "not_modified"
        return result

    parsed = feedparser.parse(fetched.content)
    if not parsed.entries and (parsed.get("bozo") or not parsed.get("version")):  # no feed type was recognised
        _record(
            sessions, ctx, source_id, status="failed:not_a_feed", error="the address did not return a feed", failed=True
        )
        result.status, result.error = "failed", "not a feed"
        return result

    now = now or dt.datetime.now(dt.UTC)
    feed_host = host_of(fetched.url)
    with tenant_session(sessions, ctx) as s:
        seen: set[str] = set()
        for entry in parsed.entries[:MAX_ENTRIES_PER_SOURCE]:
            title = clean_text(entry.get("title", ""), 500)
            link = (entry.get("link") or "").strip()
            if not title:
                result.skipped["no_title"] += 1
                continue
            if not link:
                result.skipped["no_link"] += 1
                continue
            link = urljoin(fetched.url, link)
            if urlsplit(link).scheme not in ("http", "https"):
                result.skipped["not_web"] += 1
                continue
            try:
                key = leads.source_hash(link)
            except ValueError:
                result.skipped["not_web"] += 1
                continue
            if key in seen:
                result.skipped["repeat_in_feed"] += 1
                continue
            seen.add(key)
            outlet = host_of(link)
            rule = sources.rule_for(rules, outlet)
            if rule == "block":
                result.skipped["blocked_outlet"] += 1
                continue
            published = entry_time(entry)
            if stale_reason(published, link, now, max_age):
                result.skipped["stale"] += 1
                continue
            if s.scalar(select(Lead.id).where(Lead.source_hash == key)) is not None:
                result.skipped["already_a_lead"] += 1
                continue
            link_only = rule == "link_only" or (fetched.tdm_reserved and outlet == feed_host)
            leads.get_or_create(
                s,
                source_url=link,
                title=title,
                summary=clean_text(entry.get("summary", ""), 1000) or None,
                source_id=source_id,
                published_at=published,
                outlet=outlet,
                link_only=link_only,
            )
            result.new_leads += 1
        _apply_status(s, source_id, status="ok", etag=fetched.etag, last_modified=fetched.last_modified)
    return result


def run_all(sessions: sessionmaker[Session], ctx: TenantContext, fetcher: Fetcher | None = None) -> list[ScoutResult]:
    """Scout every enabled source of one tenant. A failing source never stops the others."""
    fetcher = fetcher or Fetcher()
    with tenant_session(sessions, ctx) as s:
        ids = [src.id for src in sources.all_sources(s, enabled_only=True)]
    return [run_source(sessions, ctx, source_id, fetcher) for source_id in ids]


def _apply_status(
    s: Session,
    source_id: uuid.UUID,
    *,
    status: str,
    error: str | None = None,
    failed: bool = False,
    etag: str | None = None,
    last_modified: str | None = None,
) -> None:
    src = s.scalars(select(Source).where(Source.id == source_id).with_for_update()).first()
    if src is None:
        return
    src.last_fetched_at, src.last_status, src.last_error, src.updated_at = func.now(), status, error, func.now()
    src.consecutive_failures = src.consecutive_failures + 1 if failed else 0
    if etag is not None or last_modified is not None:
        src.etag, src.last_modified = etag, last_modified


def _record(sessions, ctx, source_id, **kw) -> None:
    with tenant_session(sessions, ctx) as s:
        _apply_status(s, source_id, **kw)
